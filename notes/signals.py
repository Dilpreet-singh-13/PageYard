import logging

from django.contrib.postgres.search import SearchVector
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete
from django.dispatch import receiver

from .models import Note, NoteAttachment, Tag
from .rag.indexing import schedule_note_indexing

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Note)
def update_note_search_vector(sender, instance, created, update_fields, **kwargs):
    """
    Rebuild search_vector after any save that changes content, and schedule
    debounced RAG chunk indexing for active notes.

    Uses .update() rather than instance.save() deliberately:
    - update() is a direct SQL UPDATE — no model overhead, no signals fired, no risk of recursion.
    - Checking update_fields means trash(), restore(), and toggle_star() calls
      (which pass explicit update_fields with no content fields) skip FTS work entirely.
    """
    content_fields = {"title", "raw_content"}  # fields taken from Note model
    content_changed = (
        created
        or update_fields is None
        or bool(content_fields.intersection(update_fields))
    )
    restored = (
        update_fields is not None
        and "status" in update_fields
        and instance.status == Note.Status.ACTIVE
    )

    if content_changed:
        Note.objects.filter(pk=instance.pk).update(
            search_vector=SearchVector("title", weight="A")
            + SearchVector("raw_content", weight="B")
        )

    if instance.status == Note.Status.ACTIVE and (content_changed or restored):
        schedule_note_indexing(instance.pk)


@receiver(m2m_changed, sender=Note.tags.through)
def reindex_note_on_tags_change(sender, instance, action, reverse, **kwargs):
    """Re-schedule RAG indexing when a note's tags change."""
    if reverse:
        if action == "pre_clear":
            instance._cleared_notes = list(
                instance.notes.active().values_list("id", flat=True)
            )
        elif action in {"post_add", "post_remove", "post_clear"}:
            for note_id in kwargs.get("pk_set") or getattr(
                instance, "_cleared_notes", []
            ):
                schedule_note_indexing(note_id)
    elif (
        action in {"post_add", "post_remove", "post_clear"}
        and instance.status == Note.Status.ACTIVE
    ):
        schedule_note_indexing(instance.pk)


@receiver(post_save, sender=Tag)
def reindex_notes_on_tag_rename(sender, instance, created, **kwargs):
    """Re-schedule RAG indexing for active notes when an existing tag is renamed."""
    if created:
        return
    for note_id in instance.notes.active().values_list("id", flat=True):
        schedule_note_indexing(note_id)


@receiver(pre_delete, sender=Tag)
def reindex_notes_on_tag_delete(sender, instance, **kwargs):
    """Re-schedule RAG indexing for active notes after a tag is deleted."""
    for note_id in instance.notes.active().values_list("id", flat=True):
        schedule_note_indexing(note_id)


@receiver(post_delete, sender=NoteAttachment)
def delete_attachment_file(sender, instance, using, **kwargs):
    """Rollback must leave the stored file intact, including during cascade deletes."""
    if not instance.file:
        return
    storage, key, pk = instance.file.storage, instance.file.name, instance.pk

    def cleanup():
        try:
            storage.delete(key)
        except Exception:
            from .tasks import retry_file_deletion

            logger.warning("Retrying storage deletion for attachment %s", pk)
            try:
                retry_file_deletion.apply_async(args=[key], retry=False)
            except Exception:
                logger.error("Could not queue storage deletion for attachment %s", pk)

    transaction.on_commit(cleanup, using=using)
