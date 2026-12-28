"""Unit tests for Phase 2 RAG chunking, embedding providers, and indexing pipeline."""

import re
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from celery.exceptions import Retry
from django.test import SimpleTestCase, override_settings
from httpx2 import ReadTimeout, Request, Response

from notes.models import Note, NoteIndexState
from notes.rag.chunker import chunk_markdown_note, strip_image_links
from notes.rag.embeddings import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    get_embedding_provider,
)
from notes.rag.embeddings.base import BaseEmbeddingProvider
from notes.rag.embeddings.gemini import GeminiEmbeddingProvider
from notes.rag.embeddings.openrouter import OpenRouterEmbeddingProvider
from notes.rag.indexing import compute_note_index_hash, index_note
from notes.tasks import index_note_task
from notes.render import render_markdown


class MarkdownChunkerTests(SimpleTestCase):
    def test_strip_image_links_removes_markdown_and_html_images_outside_fences(self):
        raw = (
            "Intro paragraph.\n\n"
            "![diagram](https://cdn.example.com/public/images/u/n/1234.png)\n\n"
            "Text with inline ![alt](https://example.com/a.jpg \"title\") image and "
            "![ref][img1] plus <img src=\"https://example.com/x.png\" alt=\"x\">.\n\n"
            "```markdown\n"
            "![keep-code-example](https://example.com/code.png)\n"
            "```\n"
        )
        cleaned = strip_image_links(raw)
        self.assertNotIn("cdn.example.com", cleaned)
        self.assertNotIn("example.com/a.jpg", cleaned)
        self.assertNotIn("![ref][img1]", cleaned)
        self.assertNotIn("<img", cleaned)
        self.assertIn("![keep-code-example](https://example.com/code.png)", cleaned)

    def test_image_only_note_produces_no_chunks(self):
        chunks = chunk_markdown_note(
            title="Image Note",
            raw_content="![photo](https://example.com/photo.png)\n",
        )
        self.assertEqual(chunks, [])

    def test_preserves_fences_math_tables_and_lists_and_tracks_heading_hierarchy(self):
        raw = (
            "# Architecture\n\n"
            "Overview paragraph.\n\n"
            "## Database\n\n"
            "```python\n"
            "# Not a markdown heading\n"
            "def connect():\n"
            "    return True\n"
            "```\n\n"
            "$$\n"
            "E = mc^2\n"
            "$$\n\n"
            "| Key | Value |\n"
            "| --- | --- |\n"
            "| DB | Postgres |\n\n"
            "- Item one\n"
            "  - Nested item\n"
            "- Item two\n\n"
            "## Architecture\n\n"
            "Second section with duplicate title.\n"
        )
        chunks = chunk_markdown_note(
            title="System Design",
            raw_content=raw,
            tags=["postgres", "rag"],
            target_chars=320,
            hard_max_chars=1200,
            overlap_chars=40,
        )

        self.assertGreaterEqual(len(chunks), 3)
        self.assertEqual(chunks[0].heading_path, "Architecture")
        self.assertEqual(chunks[0].heading_slug, "architecture")
        self.assertIn("Note: System Design | Tags: postgres, rag | Section: Architecture", chunks[0].contextual_text)

        db_chunks = [c for c in chunks if c.heading_path == "Architecture > Database"]
        self.assertTrue(db_chunks)
        combined_db = "\n".join(c.content for c in db_chunks)
        # Code block, math block, table, and list must each stay intact in a single chunk.
        self.assertTrue(any("def connect():" in c.content and "# Not a markdown heading" in c.content for c in db_chunks))
        self.assertTrue(any("$$\nE = mc^2\n$$" in c.content for c in db_chunks))
        self.assertTrue(any("| Key | Value |\n| --- | --- |\n| DB | Postgres |" in c.content for c in db_chunks))
        self.assertTrue(any("- Item one\n  - Nested item\n- Item two" in c.content for c in db_chunks))
        self.assertIn("def connect():", combined_db)

        dup_chunks = [c for c in chunks if c.heading_slug == "architecture_1"]
        self.assertEqual(len(dup_chunks), 1)
        self.assertEqual(dup_chunks[0].heading_path, "Architecture > Architecture")

    def test_false_or_unclosed_delimiters_leave_following_sections_searchable(self):
        for opener in ["```foo``` is great", "$$x$$ where x is positive", "~~~py", "$$"]:
            with self.subTest(opener=opener):
                raw = opener + "\n\n## Next\n\nUseful text ![picture](image.png)"
                chunks = chunk_markdown_note(title="Test", raw_content=raw)
                self.assertEqual(chunks[-1].heading_slug, "next")
                self.assertNotIn("image.png", chunks[-1].content)

    def test_code_and_shared_image_references(self):
        raw = (
            "Use `![sample](example)` and ``<img src='demo'>``.\n\n"
            "    ![code](example)\n\n"
            "![alt][shared] [details][shared] ![remove][only]\n\n"
            "[shared]: https://example.org/shared\n[only]: https://example.org/only"
        )
        cleaned = strip_image_links(raw)
        self.assertIn("`![sample](example)`", cleaned)
        self.assertIn("<img src='demo'>", cleaned)
        self.assertIn("    ![code](example)", cleaned)
        self.assertIn("[shared]: https://example.org/shared", cleaned)
        self.assertNotIn("![alt]", cleaned)
        self.assertNotIn("example.org/only", cleaned)

    def test_heading_only_note_uses_actual_rendered_ids(self):
        raw = "Overview\n====\n\n## [Read **this**](https://example.org)\n\n# x\n# x\n# x_1"
        chunks = chunk_markdown_note(title="Test", raw_content=raw)
        ids = re.findall(r'<h[1-6] id="([^"]+)"', render_markdown(raw))
        self.assertEqual(len(ids), 5)
        self.assertEqual([c.heading_slug for c in chunks], ids)
        self.assertEqual(chunks[1].heading_path, "Overview > [Read **this**](https://example.org)")

    def test_table_splits_keep_headers_and_rows(self):
        header = "| key | value |\n| --- | --- |\n"
        rows = [f"| row{i} | value |" for i in range(30)]
        chunks = chunk_markdown_note(
            title="Table", raw_content=header + "\n".join(rows), hard_max_chars=120
        )
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.content.startswith(header) for c in chunks))
        self.assertEqual([row for c in chunks for row in c.content.splitlines()[2:]], rows)

    def test_large_prose_has_overlap_and_bounded_context(self):
        words = [f"word{i:03}" for i in range(100)]
        chunks = chunk_markdown_note(
            title="Long title " * 15, tags=["Long tag " * 10],
            raw_content="# Section\n\n" + " ".join(words),
            hard_max_chars=160, overlap_chars=24,
        )
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c.contextual_text) <= 160 for c in chunks))
        parts = [c.content.split() for c in chunks]
        self.assertEqual(list(dict.fromkeys(w for part in parts for w in part)), words)
        for previous, current in zip(parts, parts[1:]):
            self.assertIn(previous[-1], current)

    def test_oversized_block_splits_without_dropping_lines(self):
        long_code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(60)) + "\n```"
        chunks = chunk_markdown_note(
            title="Big Code",
            raw_content=long_code,
            target_chars=120,
            hard_max_chars=200,
        )
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.content.startswith("```python\n") and c.content.endswith("\n```") for c in chunks))
        self.assertEqual([line for c in chunks for line in c.content.splitlines()[1:-1]], long_code.splitlines()[1:-1])
        rejoined = "\n".join(c.content for c in chunks)
        self.assertIn("x_0 = 0", rejoined)
        self.assertIn("x_59 = 59", rejoined)


class FakeEmbeddingProvider(BaseEmbeddingProvider):
    provider_name = "fake"
    supports_truncation = True

    def __init__(self, *, vectors=None, dimensions=4):
        super().__init__(model="fake-model", dimensions=dimensions, timeout=5)
        self.vectors = vectors
        self.calls = []

    def _embed_batch(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        self.calls.append((list(texts), is_query))
        if self.vectors is not None:
            return self.vectors[: len(texts)]
        return [[float(idx + 1), 0.0, 0.0, 0.0] for idx, _ in enumerate(texts)]


class EmbeddingProviderTests(SimpleTestCase):
    def test_mrl_truncation_and_l2_normalization(self):
        provider = FakeEmbeddingProvider(
            vectors=[[3.0, 4.0, 99.0, 100.0]],
            dimensions=2,
        )
        result = provider.embed_texts(["hello"], is_query=False)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]), 2)
        self.assertAlmostEqual(result[0][0], 0.6, places=6)
        self.assertAlmostEqual(result[0][1], 0.8, places=6)

    @override_settings(OPENROUTER_API_KEY="or-key")
    def test_openrouter_nemotron_prefixes_and_400_dimensions_fallback(self):
        req = Request("POST", "https://openrouter.ai/api/v1/embeddings")
        resp_400 = Response(400, request=req, json={"error": {"code": 400, "message": "unsupported dimensions"}})
        resp_200 = Response(
            200,
            request=req,
            json={
                "object": "list",
                "data": [
                    {"index": 1, "embedding": [0.0, 4.0, 3.0, 9.0]},
                    {"index": 0, "embedding": [3.0, 4.0, 0.0, 9.0]},
                ],
            },
        )
        mock_client = Mock()
        mock_client.post.side_effect = [resp_400, resp_200]
        mock_cm = Mock()
        mock_cm.__enter__ = Mock(return_value=mock_client)
        mock_cm.__exit__ = Mock(return_value=False)

        provider = OpenRouterEmbeddingProvider(
            model="nvidia/nemotron-3.5-embed-8b:free",
            dimensions=2,
            timeout=10,
        )
        with patch("notes.rag.embeddings.openrouter.httpx2.Client", return_value=mock_cm):
            vectors = provider.embed_texts(["first", "second"], is_query=False)

        self.assertEqual(mock_client.post.call_count, 2)
        first_payload = mock_client.post.call_args_list[0].kwargs["json"]
        second_payload = mock_client.post.call_args_list[1].kwargs["json"]
        self.assertEqual(first_payload["dimensions"], 2)
        self.assertNotIn("dimensions", second_payload)
        self.assertEqual(second_payload["input"], ["passage: first", "passage: second"])
        # Sorted by index 0 then 1, sliced to 2 dims, L2-normalized.
        self.assertAlmostEqual(vectors[0][0], 0.6, places=6)
        self.assertAlmostEqual(vectors[0][1], 0.8, places=6)
        self.assertAlmostEqual(vectors[1][0], 0.0, places=6)
        self.assertAlmostEqual(vectors[1][1], 1.0, places=6)

    @override_settings(OPENROUTER_API_KEY="or-key")
    def test_openrouter_query_prefix_and_error_mapping(self):
        req = Request("POST", "https://openrouter.ai/api/v1/embeddings")
        resp_429 = Response(429, request=req)
        mock_client = Mock()
        mock_client.post.return_value = resp_429
        mock_cm = Mock()
        mock_cm.__enter__ = Mock(return_value=mock_client)
        mock_cm.__exit__ = Mock(return_value=False)

        provider = OpenRouterEmbeddingProvider(
            model="nvidia/nemotron-3.5-embed-8b:free",
            dimensions=2,
            timeout=10,
        )
        with patch("notes.rag.embeddings.openrouter.httpx2.Client", return_value=mock_cm):
            with self.assertRaises(EmbeddingProviderError) as ctx:
                provider.embed_texts(["how does celery work?"], is_query=True)

        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(
            mock_client.post.call_args.kwargs["json"]["input"],
            ["query: how does celery work?"],
        )

    @override_settings(OPENROUTER_API_KEY="or-key")
    def test_openrouter_timeout_raises_retryable_error(self):
        mock_client = Mock()
        mock_client.post.side_effect = ReadTimeout("timed out")
        mock_cm = Mock()
        mock_cm.__enter__ = Mock(return_value=mock_client)
        mock_cm.__exit__ = Mock(return_value=False)

        provider = OpenRouterEmbeddingProvider(
            model="nvidia/nemotron-3.5-embed-8b:free",
            dimensions=2,
            timeout=10,
        )
        with patch("notes.rag.embeddings.openrouter.httpx2.Client", return_value=mock_cm):
            with self.assertRaises(EmbeddingProviderError) as ctx:
                provider.embed_texts(["hello"], is_query=True)

        self.assertEqual(ctx.exception.status_code, 504)
        self.assertTrue(ctx.exception.retryable)

    @override_settings(GEMINI_API_KEY="gem-key")
    def test_gemini_embedding_uses_task_type_and_dimensionality(self):
        mock_client = Mock()
        mock_client.models.embed_content.return_value = SimpleNamespace(
            embeddings=[SimpleNamespace(values=[3.0, 4.0])]
        )
        mock_cm = Mock()
        mock_cm.__enter__ = Mock(return_value=mock_client)
        mock_cm.__exit__ = Mock(return_value=False)

        provider = GeminiEmbeddingProvider(
            model="gemini-embedding-001",
            dimensions=2,
            timeout=10,
        )
        with patch("notes.rag.embeddings.gemini.genai.Client", return_value=mock_cm):
            out = provider.embed_texts(["find notes"], is_query=True)

        config = mock_client.models.embed_content.call_args.kwargs["config"]
        self.assertEqual(config.task_type, "RETRIEVAL_QUERY")
        self.assertEqual(config.output_dimensionality, 2)
        self.assertAlmostEqual(out[0][0], 0.6, places=6)

    @override_settings(
        EMBEDDING_BATCH_SIZE=2,
        EMBEDDING_PROVIDER="openrouter",
        EMBEDDING_MODEL="nvidia/nemotron-3.5-embed-8b:free",
        EMBEDDING_DIMENSIONS=768,
        EMBEDDING_TIMEOUT_SECONDS=15,
        EMBEDDING_API_KEY="",
        EMBEDDING_BASE_URL="",
    )
    def test_factory_and_batching(self):
        provider = get_embedding_provider()
        self.assertIsInstance(provider, OpenRouterEmbeddingProvider)

        fake = FakeEmbeddingProvider(dimensions=4)
        vecs = fake.embed_documents(["a", "b", "c"])
        self.assertEqual(len(vecs), 3)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0], (["a", "b"], False))
        self.assertEqual(fake.calls[1], (["c"], False))
        self.assertEqual(fake.embed_query("  question  "), [1.0, 0.0, 0.0, 0.0])
        self.assertEqual(fake.calls[-1], (["question"], True))


@override_settings(RAG_ENABLED=True)
class IndexingPipelineTests(SimpleTestCase):
    def test_index_hash_ignores_image_url_changes_but_tracks_content_and_tags(self):
        provider = FakeEmbeddingProvider()
        first = strip_image_links("Hello\n![img](https://r2.example.com/1.png)")
        second = strip_image_links("Hello\n![other](https://r2.example.com/2.png)")
        digest = compute_note_index_hash("Notes", first, ["a", "b"], provider)
        self.assertEqual(
            digest, compute_note_index_hash("Notes", second, ["b", "a"], provider)
        )
        self.assertNotEqual(
            digest, compute_note_index_hash("Notes", first, ["a", "c"], provider)
        )
        self.assertNotEqual(
            digest, compute_note_index_hash("Notes", "Edited", ["a", "b"], provider)
        )

    def test_index_note_skips_trashed_note(self):
        trashed = SimpleNamespace(status=Note.Status.TRASH)
        with (
            patch("notes.rag.indexing.NoteIndexState.objects.filter"),
            patch("notes.rag.indexing.Note.objects.prefetch_related") as mock_qs,
        ):
            mock_qs.return_value.filter.return_value.first.return_value = trashed
            outcome = index_note(uuid4(), provider=FakeEmbeddingProvider())
        self.assertEqual(outcome, "skipped")

    def test_index_note_skips_when_hash_matches(self):
        note_id = uuid4()
        provider = FakeEmbeddingProvider()
        content_hash = compute_note_index_hash("Title", "Body", ["tag1"], provider)
        note = SimpleNamespace(
            pk=note_id,
            title="Title",
            raw_content="Body",
            status=Note.Status.ACTIVE,
            created_by_id=1,
            tags=SimpleNamespace(
                all=lambda: [SimpleNamespace(name="tag1", created_by_id=1)]
            ),
        )
        state = SimpleNamespace(
            pk=uuid4(),
            revision=uuid4(),
            status=NoteIndexState.IndexStatus.INDEXED,
            content_hash=content_hash,
        )
        with (
            patch("notes.rag.indexing.Note.objects.prefetch_related") as mock_note_qs,
            patch("notes.rag.indexing.NoteIndexState.objects.filter") as mock_state_qs,
        ):
            mock_note_qs.return_value.filter.return_value.first.return_value = note
            mock_state_qs.return_value.first.return_value = state
            outcome = index_note(
                note_id, provider=provider, revision=str(state.revision)
            )
            self.assertFalse(provider.calls)
        self.assertEqual(outcome, "up_to_date")

    def test_celery_task_skips_superseded_debounce_token(self):
        note_id = uuid4()
        with patch("notes.rag.indexing.NoteIndexState.objects.filter") as states:
            states.return_value.first.return_value = SimpleNamespace(revision=uuid4())
            outcome = index_note_task.run(str(note_id), str(uuid4()))
        self.assertEqual(outcome, "superseded")
        states.assert_called_once_with(note_id=str(note_id))

    def test_celery_task_retries_on_retryable_provider_error(self):
        with (
            patch(
                "notes.tasks.index_note",
                side_effect=EmbeddingProviderError(
                    "rate limited", status_code=429, retryable=True
                ),
            ),
            patch.object(
                index_note_task, "retry", side_effect=Retry("retrying")
            ) as mock_retry,
        ):
            with self.assertRaises(Retry):
                index_note_task.run(str(uuid4()), "token")
        mock_retry.assert_called_once()

    def test_celery_task_handles_configuration_error_without_crashing(self):
        with (
            patch(
                "notes.tasks.index_note",
                side_effect=EmbeddingConfigurationError("missing key"),
            ),
        ):
            outcome = index_note_task.run(str(uuid4()), "token")
        self.assertEqual(outcome, "failed_config")
