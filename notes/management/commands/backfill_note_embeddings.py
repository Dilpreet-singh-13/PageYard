"""Management command to backfill RAG chunk embeddings for existing active notes."""

from collections import Counter

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from notes.models import Note
from notes.rag.embeddings.base import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)
from notes.rag.embeddings.service import EmbeddingService
from notes.rag.indexing import index_note
from notes.tasks import index_note_task


class Command(BaseCommand):
    help = "Backfill RAG chunk embeddings for active notes."

    def add_arguments(self, parser):
        parser.add_argument(
            "--user",
            type=str,
            default="",
            help="Optional user email or primary key to limit backfill.",
        )
        parser.add_argument(
            "--sync",
            action="store_true",
            help="Run indexing synchronously in this process instead of enqueueing Celery tasks.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-index notes even if their content hash is already up to date.",
        )
        parser.add_argument(
            "--delay",
            type=int,
            default=0,
            help="Countdown delay in seconds when enqueueing Celery tasks (default: 0).",
        )

    def handle(self, *args, **options):
        if not settings.RAG_ENABLED:
            raise CommandError("Enable RAG_ENABLED before indexing notes.")
        queryset = (
            Note.objects.active()
            .filter(created_by__ai_enabled=True)
            .order_by("created_at")
        )
        user_filter = (options["user"] or "").strip()
        if user_filter:
            User = get_user_model()
            user = User.objects.filter(email=user_filter).first()
            if user is None and user_filter.isdecimal():
                user = User.objects.filter(pk=user_filter).first()
            if user is None:
                raise CommandError(f"No user found matching '{user_filter}'.")
            queryset = queryset.filter(created_by=user)

        note_ids = queryset.values_list("id", flat=True)
        total = note_ids.count()
        if not total:
            self.stdout.write("No active notes matched.")
            return

        if not options["sync"]:
            for note_id in note_ids.iterator(chunk_size=500):
                index_note_task.apply_async(
                    args=[str(note_id)],
                    kwargs={"force": options["force"]},
                    countdown=max(0, options["delay"]),
                )
            self.stdout.write(
                self.style.SUCCESS(f"Enqueued {total} note(s) for RAG indexing.")
            )
            return

        service = EmbeddingService()
        counts: Counter[str] = Counter()
        for idx, note_id in enumerate(note_ids.iterator(chunk_size=500), start=1):
            try:
                outcome = index_note(
                    note_id,
                    embedding_service=service,
                    force=options["force"],
                )
                counts[outcome] += 1
            except (EmbeddingConfigurationError, EmbeddingProviderError) as exc:
                counts["failed"] += 1
                self.stderr.write(f"[{idx}/{total}] Note {note_id} failed: {exc}")
                if isinstance(exc, EmbeddingConfigurationError):
                    raise CommandError(str(exc)) from exc

        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        self.stdout.write(self.style.SUCCESS(f"Backfill complete: {summary}"))
