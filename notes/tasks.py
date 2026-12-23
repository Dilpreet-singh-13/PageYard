import logging
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError
from celery import shared_task
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from notes.models import Note, NoteAttachment

from .constants import STALE_PENDING_ATTACHMENT_HOURS, TRASH_RETENTION_DAYS
from .rag.embeddings.base import EmbeddingConfigurationError, EmbeddingProviderError
from .rag.indexing import index_note, is_debounce_token_current
from .utils import reconcile_pending

logger = logging.getLogger(__name__)


@shared_task(bind=True, ignore_result=True, max_retries=3, default_retry_delay=60)
def retry_file_deletion(self, key):
    """Retry an idempotent delete only while the object remains unreferenced."""
    if NoteAttachment.objects.filter(file=key).exists():
        return
    try:
        default_storage.delete(key)
    except Exception:
        raise self.retry(exc=RuntimeError("Attachment cleanup failed")) from None


def _delete_expired(candidates):
    """Lock and recheck each candidate so a concurrent restore wins over a stale scan."""
    count = 0
    ids = candidates.order_by("pk").values_list("pk", flat=True)
    for pk in ids.iterator(chunk_size=250):
        try:
            with transaction.atomic():
                row = candidates.select_for_update().filter(pk=pk).first()
                if row:
                    row.delete()
                    count += 1
        except Exception:
            logger.exception(
                "Sweep could not delete %s %s", candidates.model.__name__, pk
            )
    return count


@shared_task(ignore_result=True)
def sweep_stale_pending_attachments(
    stale_after_hours: int = STALE_PENDING_ATTACHMENT_HOURS,
) -> dict:
    """Repair missed upload confirmations after the presigned link has expired."""
    cutoff = timezone.now() - timedelta(hours=stale_after_hours)
    stale = NoteAttachment.objects.filter(
        status=NoteAttachment.UploadStatus.PENDING, created_at__lt=cutoff
    )
    counts = {"healed": 0, "deleted": 0}
    for attachment in stale.iterator(chunk_size=250):
        try:
            outcome = reconcile_pending(attachment, delete_missing=True)
        except (BotoCoreError, ClientError):
            logger.warning("Storage check failed for attachment %s", attachment.pk)
            continue
        if outcome in counts:
            counts[outcome] += 1

    logger.info("Stale upload sweep: %s", counts)
    return counts


@shared_task(ignore_result=True)
def sweep_trashed_notes(grace_period_days: int = TRASH_RETENTION_DAYS) -> int:
    cutoff = timezone.now() - timedelta(days=grace_period_days)
    count = _delete_expired(Note.objects.trashed().filter(trashed_at__lt=cutoff))
    logger.info("Swept %s trashed notes older than %s days", count, grace_period_days)
    return count


@shared_task(ignore_result=True)
def sweep_orphaned_attachments(grace_period_days: int = TRASH_RETENTION_DAYS) -> int:
    cutoff = timezone.now() - timedelta(days=grace_period_days)
    count = _delete_expired(
        NoteAttachment.objects.filter(
            status=NoteAttachment.UploadStatus.COMPLETE, orphaned_at__lt=cutoff
        )
    )
    logger.info(
        "Swept %s orphaned attachments older than %s days", count, grace_period_days
    )
    return count


@shared_task(bind=True, ignore_result=True, max_retries=3, default_retry_delay=15)
def index_note_task(
    self,
    note_id: str,
    debounce_token: str | None = None,
    *,
    force: bool = False,
) -> str:
    """Chunk and embed an active note for RAG retrieval."""
    if not settings.RAG_ENABLED:
        return "disabled"
    if not is_debounce_token_current(note_id, debounce_token):
        logger.debug("Skipping superseded RAG indexing task for note %s", note_id)
        return "superseded"

    try:
        outcome = index_note(note_id, force=force)
    except EmbeddingConfigurationError:
        logger.error(
            "Embedding provider is misconfigured; failed indexing note %s", note_id
        )
        return "failed_config"
    except EmbeddingProviderError as exc:
        if exc.retryable:
            countdown = min(120, 15 * (2**self.request.retries))
            raise self.retry(exc=exc, countdown=countdown)
        logger.warning("Non-retryable embedding error for note %s", note_id)
        return "failed_provider"

    logger.info("RAG indexing note %s -> %s", note_id, outcome)
    return outcome


@shared_task(ignore_result=True)
def resume_note_indexing(user_id):
    from .rag.retrieval import indexed_notes

    if not settings.RAG_ENABLED:
        return
    notes = Note.objects.active().filter(
        created_by_id=user_id, created_by__ai_enabled=True
    )
    missing = notes.exclude(pk__in=indexed_notes(notes).values("pk"))
    for pk in missing.values_list("pk", flat=True).iterator(chunk_size=500):
        index_note_task.delay(str(pk))


@shared_task(ignore_result=True, soft_time_limit=175, time_limit=190)
def generate_chat_answer(message_id):
    from .rag.chat import generate_answer

    generate_answer(message_id)
