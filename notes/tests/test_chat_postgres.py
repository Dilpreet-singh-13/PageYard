"""Integration coverage for a disposable PostgreSQL database with pgvector installed."""

from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from notes.models import ChatMessage, ChatSession, Note, NoteChunk, NoteIndexState, Tag
from notes.rag.chat import generate_answer, retrieve
from notes.rag.embeddings import EmbeddingProviderError
from notes.rag.indexing import index_note
from notes.rag.retrieval import InvalidScope, validate_scope

VECTOR = [1.0] + [0.0] * 767


@override_settings(
    RAG_ENABLED=True,
    EMBEDDING_PROVIDER="gemini",
    EMBEDDING_MODEL="gemini-embedding-2",
    RATELIMIT_ENABLE=False,
)
class ChatDatabaseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice@example.org")
        self.other = get_user_model().objects.create_user("bob@example.org")
        self.note = Note.objects.create(
            created_by=self.user,
            title="Garden",
            raw_content="# Herbs\n\nMint grows here.",
        )
        self.private = Note.objects.create(
            created_by=self.other, title="Private", raw_content="Mint"
        )
        self.provider = Mock(
            provider_name="gemini", model_name="gemini-embedding-2", dimensions=768
        )
        self.provider.embed_documents.side_effect = lambda texts, **kwargs: [
            VECTOR for _ in texts
        ]
        self.client.force_login(self.user)

    def index(self, note):
        return index_note(note.pk, provider=self.provider)

    def test_index_lifecycle_and_rollback(self):
        self.assertEqual(self.index(self.note), "indexed")
        self.assertEqual(self.index(self.note), "up_to_date")
        self.provider.embed_documents.assert_called_once()
        tag = Tag.objects.create(created_by=self.user, name="Spring")
        self.note.tags.add(tag)
        self.assertEqual(NoteIndexState.objects.get(note=self.note).status, "pending")
        self.index(self.note)
        tag.name = "Autumn"
        tag.save()
        self.index(self.note)
        self.assertIn("Autumn", self.provider.embed_documents.call_args.args[0][0])
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.note.tags.clear()
            raise RuntimeError
        self.assertEqual(NoteIndexState.objects.get(note=self.note).status, "indexed")
        tag.delete()
        self.index(self.note)
        self.assertNotIn("Autumn", self.provider.embed_documents.call_args.args[0][0])
        self.note.trash()
        self.assertFalse(retrieve(self.user, {}, "Mint").sources)
        self.note.restore()
        self.assertEqual(self.index(self.note), "up_to_date")
        self.note.delete()
        self.assertFalse(NoteChunk.objects.exists())

    def test_worker_finishing_last_cannot_replace_newer_chunks(self):
        def edit_during_embedding(texts, **kwargs):
            self.note.raw_content = "Basil"
            self.note.save()
            self.provider.embed_documents.side_effect = lambda texts, **kwargs: [
                VECTOR for _ in texts
            ]
            self.index(self.note)
            return [VECTOR for _ in texts]

        self.provider.embed_documents.side_effect = edit_during_embedding
        self.assertEqual(self.index(self.note), "superseded")
        self.assertEqual(self.note.chunks.get().content, "Basil")

    def test_deletion_during_embedding(self):
        def delete_during_embedding(texts, **kwargs):
            self.note.delete()
            return [VECTOR for _ in texts]

        self.provider.embed_documents.side_effect = delete_during_embedding
        self.assertEqual(self.index(self.note), "skipped")
        self.assertFalse(NoteChunk.objects.exists())

    @patch("notes.rag.retrieval.get_embedding_provider")
    def test_scopes_and_hybrid_search(self, embeddings):
        self.index(self.note)
        self.index(self.private)
        embeddings.return_value.embed_query.return_value = VECTOR
        result = retrieve(self.user, {}, "Mint")
        self.assertEqual([s.note_id for s in result.sources], [str(self.note.pk)])
        # The mocked query vector matches even without any shared keywords.
        result = retrieve(self.user, {}, "botanical")
        self.assertEqual([s.note_id for s in result.sources], [str(self.note.pk)])
        embeddings.return_value.embed_query.side_effect = EmbeddingProviderError(
            "outage"
        )
        self.assertFalse(retrieve(self.user, {}, "botanical").sources)
        result = retrieve(self.user, {}, "Garden")
        self.assertEqual(result.sources[0].title, "Garden")
        self.assertIn("keyword", result.notice)
        with self.assertRaises(InvalidScope):
            validate_scope(self.user, {"note_ids": [str(self.private.pk)]})
        tag = Tag.objects.create(created_by=self.user, name="Plants")
        self.note.tags.add(tag)
        scope = validate_scope(
            self.user, {"tag_ids": [str(tag.pk)], "starred_only": True}
        )
        self.assertFalse(retrieve(self.user, scope, "Mint").sources)
        self.note.is_starred = True
        self.note.save(update_fields=["is_starred"])
        self.assertTrue(retrieve(self.user, scope, "Mint").bypassed)
        tag.delete()
        self.assertFalse(retrieve(self.user, scope, "Mint").sources)

    def ask(self, **overrides):
        data = {
            "question": "What grows?",
            "request_id": str(uuid4()),
            "scope": {"note_ids": [str(self.note.pk)]},
            **overrides,
        }
        return self.client.post(
            reverse("notes:chat_ask"), data, content_type="application/json"
        )

    @patch("notes.rag.chat.get_ai_model")
    def test_duplicate_delivery_citations_and_thread_ownership(self, model):
        request_id = str(uuid4())
        response = self.ask(request_id=request_id)
        self.assertEqual(response.status_code, 202)
        turn = response.json()
        self.assertEqual(self.ask(request_id=request_id).json(), turn)
        session = turn["session_id"]
        self.assertEqual(self.ask(session_id=session).status_code, 409)
        model.return_value.generate_text.return_value = "Mint [1]"
        generate_answer(turn["message_id"])
        generate_answer(turn["message_id"])
        model.return_value.generate_text.assert_called_once()
        history = reverse("notes:chat_history")
        reply = self.client.get(history, {"id": session}).json()["messages"][-1]
        self.assertEqual(reply["status"], "complete")
        self.assertIn(str(self.note.pk), reply["citations"][0]["url"])
        self.note.trash()
        reply = self.client.get(history, {"id": session}).json()["messages"][-1]
        self.assertNotIn("url", reply["citations"][0])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(history, {"id": session}).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("notes:chat_status", args=[turn["message_id"]])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("notes:chat_delete", args=[session])).status_code,
            404,
        )

    def test_abandoned_answer_and_deleted_session(self):
        turn = self.ask().json()
        ChatMessage.objects.filter(pk=turn["message_id"]).update(
            updated_at=timezone.now() - timedelta(minutes=6)
        )
        response = self.client.get(
            reverse("notes:chat_status", args=[turn["message_id"]])
        )
        self.assertEqual(response.json()["status"], "failed")
        self.client.post(reverse("notes:chat_delete", args=[turn["session_id"]]))
        generate_answer(turn["message_id"])
        self.assertFalse(ChatSession.objects.exists())
        self.assertFalse(ChatMessage.objects.exists())

    @patch("notes.rag.chat.get_ai_model")
    @patch("accounts.views.resume_note_indexing.apply_async")
    def test_ai_preference_stops_pending_work_and_resumes(self, enqueue, provider):
        turn = self.ask().json()
        url = reverse("accounts:ai-preference")
        self.client.post(url, {})
        self.user.refresh_from_db()
        self.assertFalse(self.user.ai_enabled)
        self.assertEqual(self.client.get(reverse("notes:chat")).status_code, 404)
        generate_answer(turn["message_id"])
        provider.assert_not_called()
        self.assertEqual(
            ChatMessage.objects.get(pk=turn["message_id"]).status, "failed"
        )
        self.assertEqual(self.index(self.note), "skipped")
        self.provider.embed_documents.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"ai_enabled": "on"})
        enqueue.assert_called_once_with(args=[self.user.pk], retry=False)
        self.assertTrue(ChatSession.objects.filter(user=self.user).exists())
