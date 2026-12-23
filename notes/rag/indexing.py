"""RAG indexing service and debounced scheduling helpers."""

import hashlib
import json
import logging
import uuid
from collections.abc import Sequence

from django.conf import settings
from django.contrib.postgres.search import SearchVector
from django.db import models, transaction
from django.utils import timezone

from notes.models import Note, NoteChunk, NoteIndexState

from .chunker import chunk_markdown_note, strip_image_links
from .constants import (
    CHUNKER_VERSION,
    INDEX_DEBOUNCE_SECONDS,
)
from .embeddings.base import EmbeddingConfigurationError, EmbeddingProviderError
from .embeddings.service import EmbeddingService, compute_centroid

logger = logging.getLogger(__name__)


def compute_note_index_hash(
    *,
    title: str,
    raw_content: str,
    tag_names: Sequence[str],
    provider_name: str,
    model_name: str,
    dimensions: int,
) -> str:
    """Return a deterministic SHA-256 fingerprint for a note's indexed representation."""
    cleaned_body = strip_image_links(raw_content)
    payload = {
        "chunker_version": CHUNKER_VERSION,
        "provider": provider_name,
        "model": model_name,
        "dimensions": dimensions,
        "title": (title or "").strip(),
        "body": cleaned_body,
        "tags": sorted({t.strip() for t in tag_names if t and t.strip()}),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def schedule_note_indexing(note_id, *, delay_seconds=INDEX_DEBOUNCE_SECONDS):
    from notes.tasks import index_note_task

    revision = uuid.uuid4()
    pending = {"revision": revision, "status": NoteIndexState.IndexStatus.PENDING}
    if (
        not settings.RAG_ENABLED
        or not Note.objects.filter(
            pk=note_id,
            created_by__ai_enabled=True,
        ).exists()
    ):
        # Invalidate old results even while automatic indexing is switched off.
        NoteIndexState.objects.filter(note_id=note_id).update(**pending)
        return
    NoteIndexState.objects.update_or_create(note_id=note_id, defaults=pending)

    def enqueue():
        try:
            index_note_task.apply_async(
                args=[str(note_id), str(revision)], countdown=delay_seconds, retry=False
            )
        except Exception:
            # A later backfill can recover the durable pending row.
            logger.error("Indexing could not be queued for note %s", note_id)

    transaction.on_commit(enqueue)


def is_debounce_token_current(note_id, token):
    return (
        not token
        or NoteIndexState.objects.filter(note_id=note_id, revision=token).exists()
    )


def index_note(note_id, *, embedding_service=None, force=False):
    if not settings.RAG_ENABLED:
        return "disabled"

    # Read the revision first. A concurrent edit invalidates even a partially read snapshot.
    state = NoteIndexState.objects.filter(note_id=note_id).first()
    note = (
        Note.objects.prefetch_related("tags")
        .filter(pk=note_id, created_by__ai_enabled=True)
        .first()
    )
    if note is None or note.status != Note.Status.ACTIVE:
        return "skipped"
    if state is None:
        with transaction.atomic():
            if (
                not Note.objects.active()
                .select_for_update()
                .filter(pk=note_id)
                .exists()
            ):
                return "skipped"
            state, created = NoteIndexState.objects.get_or_create(note_id=note_id)
            if not created:
                return "superseded"
            note = Note.objects.prefetch_related("tags").get(pk=note_id)

    tags = [
        tag.name for tag in note.tags.all() if tag.created_by_id == note.created_by_id
    ]
    current = NoteIndexState.objects.filter(pk=state.pk, revision=state.revision)
    try:
        service = embedding_service or EmbeddingService()
        digest = compute_note_index_hash(
            title=note.title,
            raw_content=note.raw_content,
            tag_names=tags,
            provider_name=service.provider_name,
            model_name=service.model_name,
            dimensions=service.dimensions,
        )
        if not force and digest == state.content_hash:
            current.update(status=NoteIndexState.IndexStatus.INDEXED, last_error="")
            return "up_to_date"

        chunks = chunk_markdown_note(
            title=note.title, raw_content=note.raw_content, tags=tags
        )
        eligible = current.filter(
            note__created_by__ai_enabled=True, note__status=Note.Status.ACTIVE
        )
        vectors = service.embed_documents(
            [chunk.contextual_text for chunk in chunks], can_continue=eligible.exists
        )
        if chunks and not vectors:
            return "superseded"
        centroid = compute_centroid(
            vectors, weights=[chunk.char_count for chunk in chunks]
        )
    except (EmbeddingConfigurationError, EmbeddingProviderError) as exc:
        current.exclude(status=NoteIndexState.IndexStatus.INDEXED).update(
            status=NoteIndexState.IndexStatus.FAILED, last_error=type(exc).__name__
        )
        raise

    # Never hold a database lock across a provider call. Lock in note -> state order.
    with transaction.atomic():
        if not Note.objects.active().select_for_update().filter(pk=note_id).exists():
            return "skipped"
        if not eligible.select_for_update(of=("self",)).exists():
            return "superseded"
        NoteChunk.objects.filter(note=note).delete()
        NoteChunk.objects.bulk_create(
            [
                NoteChunk(
                    note=note,
                    chunk_index=chunk.chunk_index,
                    heading_path=chunk.heading_path,
                    heading_slug=chunk.heading_slug,
                    content=chunk.content,
                    contextual_text=chunk.contextual_text,
                    char_count=chunk.char_count,
                    embedding=vector,
                )
                for chunk, vector in zip(chunks, vectors, strict=True)
            ]
        )
        NoteChunk.objects.filter(note=note).update(
            search_vector=(
                SearchVector(models.Value(note.title), weight="A")
                + SearchVector("heading_path", weight="A")
                + SearchVector("content", weight="B")
            )
        )
        current.update(
            status=NoteIndexState.IndexStatus.INDEXED,
            content_hash=digest,
            embedding_provider=service.provider_name,
            embedding_model=service.model_name,
            embedding_dimensions=service.dimensions,
            index_version=CHUNKER_VERSION,
            note_centroid=centroid,
            last_error="",
            indexed_at=timezone.now(),
            updated_at=timezone.now(),
        )
    return "indexed" if chunks else "indexed_empty"
