from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.http import Http404
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve, reverse

from notes.ai.providers import AIProviderError
from notes.ai.views import note_ai_summarize_view
from notes.rag.chat import answer_turn, render_answer, retrieve, rewrite
from notes.rag.chunker import chunk_markdown_note, strip_image_links
from notes.rag.embeddings import EmbeddingProviderError
from notes.rag.embeddings.gemini import GeminiEmbeddingProvider
from notes.rag.embeddings.openrouter import OpenRouterEmbeddingProvider
from notes.rag.indexing import index_note
from notes.rag.retrieval import (
    SOURCE_BUDGET,
    InvalidScope,
    Result,
    Source,
    _pack_sources,
    full_notes,
    fuse,
    validate_scope,
)
from notes.rag.views import _parse_question, ask
from notes.tasks import index_note_task


class ChatUnitTests(SimpleTestCase):
    @override_settings(RAG_ENABLED=True)
    def test_preference_defaults_on_and_blocks_both_assistants_when_off(self):
        request = RequestFactory().post("/chat/ask/")
        request.user = get_user_model()(pk=42, email="reader@example.org")
        self.assertTrue(request.user.ai_enabled)
        request.user.ai_enabled = False
        with self.assertRaises(Http404):
            ask(request)
        self.assertEqual(note_ai_summarize_view(request, uuid4()).status_code, 403)
        html = render_to_string("profile.html", request=request)
        self.assertIn(reverse("accounts:ai-preference"), html)
        self.assertNotIn("brain-chat.js", html)
        self.assertNotIn('aria-describedby="ai-preference-description" checked', html)

    @override_settings(EMBEDDING_BATCH_SIZE=1)
    def test_opt_out_stops_remaining_embedding_batches(self):
        provider = GeminiEmbeddingProvider(
            model="gemini-embedding-2", dimensions=2, timeout=10
        )
        with patch.object(provider, "_embed_batch", return_value=[[1.0, 0.0]]) as embed:
            result = provider.embed_documents(
                ["a", "b"], can_continue=Mock(side_effect=[True, False])
            )
        self.assertEqual(result, [])
        embed.assert_called_once_with(["a"], is_query=False)

    def test_gemini_two_batches_distinct_documents_and_formats_questions(self):
        provider = GeminiEmbeddingProvider(
            model="gemini-embedding-2", api_key="mock", dimensions=768, timeout=10
        )
        with patch("notes.rag.embeddings.gemini.genai.Client") as client:
            embed = client.return_value.__enter__.return_value.models.embed_content
            vector = SimpleNamespace(values=[1.0] * 768)
            embed.side_effect = [
                SimpleNamespace(embeddings=[vector, vector]),
                SimpleNamespace(embeddings=[vector]),
            ]
            docs = provider.embed_texts(["Note: Garden\n\nThyme", "Mint"])
            provider.embed_texts(["What grows?"], is_query=True)
        self.assertEqual(len(docs), 2)
        batch, query = [call.kwargs for call in embed.call_args_list]
        self.assertIsNone(batch["config"].task_type)
        self.assertEqual(batch["config"].output_dimensionality, 768)
        self.assertEqual(
            [c.parts[0].text for c in batch["contents"]],
            ["title: Garden | text: Thyme", "title: none | text: Mint"],
        )
        self.assertEqual(
            query["contents"][0].parts[0].text,
            "task: question answering | query: What grows?",
        )

    def test_invalid_batch_indices_and_unknown_truncation(self):
        provider = OpenRouterEmbeddingProvider(
            model="unknown", api_key="mock", dimensions=2, timeout=10
        )
        item = {"index": 0, "embedding": [1, 1, 2]}
        for items in [[item], [item, item]]:
            with (
                patch.object(
                    provider, "_post_embeddings", return_value={"data": items}
                ),
                self.assertRaises(EmbeddingProviderError),
            ):
                provider.embed_texts(["doc"] * len(items))

    def test_markdown_cleanup_and_long_headings(self):
        code = "~~~\na\n\n\nb\n~~~"
        self.assertEqual(
            strip_image_links("![a][ID]\n[id]: https://example.org/image\n" + code),
            code,
        )
        chunks = chunk_markdown_note(
            title="X", raw_content="# " + "A" * 4000 + "\n\n" + "body " * 800
        )
        self.assertTrue(
            all(len(c.content) <= 2400 and len(c.heading_path) <= 512 for c in chunks)
        )

    def test_full_note_limit_is_strict(self):
        notes = MagicMock()
        rows = notes.order_by.return_value.annotate.return_value.values_list.return_value.__getitem__.return_value
        for length in [24999, 25000]:
            rows.iterator.return_value = [(uuid4(), "Title", "a" * length, Mock())]
            self.assertEqual(full_notes(notes) is None, length == 25000)

    def test_fusion_is_stable_and_rewards_both_signals(self):
        self.assertEqual(fuse(["a", "c"], ["b", "c"]), ["c", "a", "b"])

    @patch("notes.rag.chat.rewrite")
    @patch("notes.rag.chat.full_notes")
    def test_whole_notes_skip_search_even_for_empty_selection(self, full, rewrite):
        user = get_user_model()(pk=42)
        for sources in [[], [Source("1", "Garden", "Mint", "v")]]:
            full.return_value = sources
            result = retrieve(user, {"starred_only": True}, "What about it?")
            self.assertTrue(result.bypassed)
            self.assertEqual(result.sources, sources)
        rewrite.assert_not_called()

    def test_source_limits_preserve_rank_and_allow_more_from_a_single_note(self):
        a = [Source("a", "A", str(i), "v") for i in range(10)]
        b = [Source("b", "B", str(i), "v") for i in range(4)]
        self.assertEqual(_pack_sources(a), a[:8])
        self.assertEqual(_pack_sources(a + b), a[:3] + b[:3])

    def test_source_budget_includes_title_heading_and_overhead(self):
        exact = Source("1", "A", "x" * (SOURCE_BUDGET - 66), "v", "B")
        too_long = Source("1", "A", exact.text, "v", "BC")
        small = Source("2", "Title", "Body", "v")
        self.assertEqual(_pack_sources([too_long, exact, small]), [exact])

    @override_settings(RAG_ENABLED=True)
    @patch("notes.rag.views.is_ratelimited", return_value=False)
    def test_invalid_chat_requests_return_bad_request(self, limit):
        valid = {"question": "What grows?", "request_id": str(uuid4())}
        for payload in [
            [],
            {},
            {**valid, "question": 42},
            {**valid, "question": "  "},
            {**valid, "question": "a" * 2001},
            {**valid, "question": "a\x00b"},
            {**valid, "question": "\ud800"},
            {**valid, "request_id": "bad"},
            {**valid, "session_id": False},
            {**valid, "scope": None},
        ]:
            with self.subTest(payload=payload):
                request = RequestFactory().post(
                    "/chat/ask/", payload, content_type="application/json"
                )
                request.user = get_user_model()(pk=42)
                self.assertEqual(ask(request).status_code, 400)

    def test_new_chat_defaults_to_all_notes_and_followups_inherit_scope(self):
        request_id, session_id = uuid4(), uuid4()
        for session in (None, session_id):
            payload = {
                "question": "  Mint? ",
                "request_id": str(request_id),
                "session_id": str(session or ""),
            }
            request = RequestFactory().post(
                "/chat/ask/", payload, content_type="application/json"
            )
            request.user = get_user_model()(pk=42)
            expected_scope = (
                None
                if session
                else {"note_ids": [], "tag_ids": [], "starred_only": False}
            )
            self.assertEqual(
                _parse_question(request), ("Mint?", request_id, session, expected_scope)
            )

    def test_scope_requires_typed_filters(self):
        user = get_user_model()(pk=42)
        for scope in [
            None,
            {"tags": []},
            {"note_ids": ["bad"]},
            {"starred_only": "false"},
        ]:
            with self.assertRaises(InvalidScope):
                validate_scope(user, scope)

    @override_settings(RAG_ENABLED=False)
    def test_disabled_skips_background_work(self):
        self.assertEqual(index_note(uuid4()), "disabled")
        self.assertEqual(index_note_task.run(str(uuid4())), "disabled")

    @override_settings(RAG_ENABLED=True)
    def test_templates_and_named_routes(self):
        for route, args in [("dashboard", []), ("chat", []), ("chat_thread", [uuid4()])]:
            request = RequestFactory().get(reverse(f"notes:{route}", args=args))
            request.resolver_match = resolve(request.path)
            request.user = get_user_model()(pk=42, email="reader@example.org")
            drawer = route == "dashboard"
            template = "notes/dashboard_base.html" if drawer else "notes/chat.html"
            html = render_to_string(template, request=request)
            self.assertIn(reverse("notes:chat_ask"), html)
            self.assertEqual(html.count("brain-chat.js"), 1)
            self.assertEqual(html.count('x-data="brainChat"'), 1)
            self.assertIn('id="sidebar"', html)
            self.assertIn('data-drawer="yes"' if drawer else 'data-drawer="no"', html)
            self.assertEqual('aria-label="Open in workspace"' in html, drawer)
            self.assertIn(reverse("notes:privacy_policy_page"), html)
            self.assertIn("csrfmiddlewaretoken", html)

    @override_settings(RAG_ENABLED=True)
    @patch("notes.rag.views.is_ratelimited", return_value=True)
    def test_rate_limit(self, limit):
        request = RequestFactory().post("/chat/ask/")
        request.user = get_user_model()(pk=42)
        self.assertEqual(ask(request).status_code, 429)

    @patch("notes.rag.chat.get_ai_model")
    def test_followup_rewrite_timeout(self, model):
        model.return_value.generate_text.side_effect = AIProviderError("timeout")
        self.assertEqual(
            rewrite("What about it?", [{"question": "Mint?"}]), "What about it?"
        )
        model.assert_called_once_with(timeout=5)

    @patch("notes.rag.chat.recent_history", return_value=[])
    @patch("notes.rag.chat.retrieve")
    @patch("notes.rag.chat.versions", return_value={"1": "v"})
    @patch("notes.rag.chat.get_ai_model")
    def test_only_known_citations_are_persisted(
        self, model, versions, retrieve, history
    ):
        msg = Mock()
        msg.session.messages.get.return_value.content = "What grows?"
        retrieve.return_value = Result([Source("1", "Garden", "Mint", "v")])
        model.return_value.generate_text.return_value = "Mint [1] [9]"
        text, refs, meta = answer_turn(msg)
        self.assertNotIn("[9]", text)
        self.assertEqual([ref["number"] for ref in refs], [1])
        self.assertNotIn("Mint", str(refs))
        retrieve.return_value = Result([])
        answer_turn(msg)
        model.assert_called_once()

    def test_answer_markup_excludes_external_media_and_instructions(self):
        html = render_answer(
            "**Mint** ![image](https://example.com/i) <script>bad()</script>"
        )
        self.assertIn("<strong>Mint</strong>", html)
        self.assertNotIn("example.com", html)
        self.assertNotIn("<script", html)
