from datetime import timedelta
from unittest.mock import patch

from botocore.exceptions import EndpointConnectionError
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from notes.models import Note, NoteAttachment, Tag
from notes.tasks import (
    retry_file_deletion,
    sweep_orphaned_attachments,
    sweep_stale_pending_attachments,
    sweep_trashed_notes,
)
from notes.utils import reconcile_pending


@override_settings(
    RAG_ENABLED=False,
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class PageTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("writer@example.org")
        self.other = get_user_model().objects.create_user("reader@example.org")
        self.note = Note.objects.create(title="Basil", created_by=self.owner)
        self.client.force_login(self.owner)

    def url(self, name):
        return reverse(f"notes:{name}", args=[self.note.pk])

    def attachment(self):
        item = NoteAttachment(
            note=self.note,
            uploaded_by=self.owner,
            original_filename="a.png",
            mime_type="image/png",
            file_size=10,
        )
        item.file.name = f"public/images/{self.owner.pk}/{self.note.pk}/{item.pk}.png"
        item.save()
        return item

    def test_partial_save_keeps_render_and_preview_in_sync(self):
        self.note.raw_content = "**New**"
        self.note.save(update_fields=["is_starred"])
        self.note.save(update_fields=["raw_content"])
        saved = Note.objects.get(pk=self.note.pk)
        self.assertEqual(saved.plain_preview, "New")
        self.assertIn("<strong>New</strong>", saved.rendered_content)
        with self.assertNumQueries(1):
            self.assertEqual(Note.objects.only("title").get(pk=saved.pk).title, "Basil")

    def test_preserve_markdown_spacing_and_bound_draft(self):
        body = "    indented code  \n"
        url = self.url("note_edit_page")
        response = self.client.post(url, {"title": "", "raw_content": body})
        self.assertContains(response, body)
        self.client.post(url, {"title": "Example", "raw_content": body})
        self.note.refresh_from_db()
        self.assertEqual(self.note.raw_content, body)

    def test_cards_use_a_bounded_query_count(self):
        Note.objects.create(
            created_by=self.owner, title="Second", raw_content="`example`"
        )
        with self.assertNumQueries(2):
            pages = list(Note.objects.by_user(self.owner).active().for_cards())
            self.assertIn("`example`", [page.preview_fallback for page in pages])
            for page in pages:
                self.assertIn("raw_content", page.get_deferred_fields())
                list(page.tags.all())

    def test_page_actions_follow_lifecycle(self):
        create = reverse("notes:new_note_page")
        self.assertEqual(self.client.get(create).status_code, 405)
        self.assertEqual(self.client.post(create).status_code, 302)
        self.assertEqual(self.client.get(self.url("trash_note_page")).status_code, 405)
        self.assertEqual(
            self.client.delete(self.url("note_delete_page")).status_code, 404
        )
        self.assertEqual(self.client.post(self.url("trash_note_page")).status_code, 204)
        for endpoint in (
            "toggle_star_page",
            "note_edit_page",
            "note_tag_add_page",
            "note_attachment_presign",
            "trash_note_page",
        ):
            self.assertEqual(self.client.post(self.url(endpoint)).status_code, 404)
        self.assertEqual(self.client.get(self.url("note_detail_page")).status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.delete(self.url("note_delete_page")).status_code, 404
        )
        self.assertEqual(
            self.client.post(self.url("restore_note_page")).status_code, 404
        )
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.post(self.url("restore_note_page")).status_code, 204
        )
        self.assertEqual(self.client.get(self.url("note_edit_page")).status_code, 200)

    def test_trash_count_excludes_related_rows(self):
        self.attachment()
        self.note.trash()
        response = self.client.post(reverse("notes:empty_trash_page"))
        self.assertEqual(
            str(next(iter(get_messages(response.wsgi_request)))),
            "1 page permanently deleted.",
        )

    def test_filters_cannot_broaden_results(self):
        url = reverse("notes:notes_search_page")
        tag = Tag.objects.create(name="Herbs", created_by=self.other)
        for params in (
            {"tag": "bad"},
            {"tag": tag.pk},
            {"start_date": "2026-02-30"},
            {"end_date": "tomorrow"},
            {"start_date": "2026-06-01", "end_date": "2025-06-01"},
        ):
            response = self.client.get(url, params, HTTP_HX_REQUEST="true")
            self.assertNotContains(response, "Basil")
        self.assertContains(self.client.get(url, {"q": "Basil"}), "Basil")
        self.assertEqual(self.client.get("/pages/not-a-uuid/").status_code, 404)

    def test_tag_counts_use_active_pages_only(self):
        tag = Tag.objects.create(name="Plants", created_by=self.owner)
        self.note.tags.add(tag)
        url = reverse("notes:tag_list_page")
        self.assertContains(self.client.get(url), "1 page")
        self.note.trash()
        self.assertContains(self.client.get(url), "0 pages")

    @patch("notes.views.get_r2_client")
    def test_bad_presign_requests_never_leave_pending_rows(self, client):
        url = self.url("note_attachment_presign")
        data = {"filename": "a.png", "mime_type": "image/png", "size": 10}
        for payload in (
            [],
            {**data, "size": -1},
            {**data, "size": True},
            {**data, "filename": "a"},
            {**data, "mime_type": []},
        ):
            self.assertIn(
                self.client.post(
                    url, payload, content_type="application/json"
                ).status_code,
                (400, 415),
            )
        client.assert_not_called()
        client.return_value.generate_presigned_url.side_effect = RuntimeError
        self.assertEqual(
            self.client.post(url, data, content_type="application/json").status_code,
            500,
        )
        self.assertFalse(NoteAttachment.objects.exists())

    @patch("notes.utils._r2_object_exists", return_value=True)
    def test_confirm_retry_and_relink(self, exists):
        item = self.attachment()
        url = reverse("notes:note_attachment_complete", args=[item.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 200)
        exists.assert_called_once()
        item.refresh_from_db()
        self.assertIsNotNone(item.orphaned_at)
        response = self.client.post(
            self.url("note_edit_page"),
            {
                "title": "Basil",
                "raw_content": f"![image](https://example.org/{item.file.name})",
            },
        )
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertIsNone(item.orphaned_at)
        self.assertEqual(sweep_orphaned_attachments.run(0), 0)

    @patch("notes.utils._r2_object_exists")
    def test_sweep_rechecks_after_storage_call(self, exists):
        item = self.attachment()
        NoteAttachment.objects.update(created_at=timezone.now() - timedelta(days=2))
        exists.side_effect = EndpointConnectionError(endpoint_url="https://example.org")
        self.assertEqual(
            sweep_stale_pending_attachments.run(), {"healed": 0, "deleted": 0}
        )

        def confirm(key):
            NoteAttachment.objects.filter(pk=item.pk).update(status="complete")
            return False

        exists.side_effect = confirm
        self.assertEqual(reconcile_pending(item, delete_missing=True), "complete")
        self.assertTrue(NoteAttachment.objects.filter(pk=item.pk).exists())

    @patch("notes.tasks.retry_file_deletion.apply_async")
    @patch("notes.tasks.default_storage.delete", side_effect=OSError)
    def test_storage_deleted_only_after_commit_and_retried(self, delete, retry):
        item = self.attachment()
        key = item.file.name
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                item.delete()
                raise RuntimeError
        delete.assert_not_called()
        retry_file_deletion.run(key)
        delete.assert_not_called()
        self.note.trash()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(sweep_trashed_notes.run(0), 1)
            delete.assert_not_called()
        delete.assert_called_once_with(key)
        retry.assert_called_once_with(args=[key], retry=False)
        self.assertEqual(sweep_trashed_notes.run(0), 0)

    @override_settings(PAGEYARD_THEME="sandstone")
    def test_theme_across_public_account_and_workspace(self):
        for name in (
            "notes:home",
            "notes:dashboard",
            "notes:all_notes_view",
            "notes:privacy_policy_page",
            "accounts:profile",
        ):
            self.assertContains(self.client.get(reverse(name)), "sandstone-dusk")
        self.client.logout()
        for name in ("account_login", "account_signup"):
            self.assertContains(self.client.get(reverse(name)), "sandstone-dusk")
