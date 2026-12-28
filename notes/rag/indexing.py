"""RAG indexing service and debounced scheduling helpers."""

import hashlib
import json
import logging
import uuid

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
from .embeddings import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    get_embedding_provider,
)

logger = logging.getLogger(__name__)


def compute_note_index_hash(title, cleaned_content, tags, provider):
    """Keep the serialized keys stable so existing embeddings can be reused."""
    payload = {
        "chunker_version": CHUNKER_VERSION,
        "provider": provider.provider_name,
        "model": provider.model_name,
        "dimensions": provider.dimensions,
        "title": title.strip(),
        "body": cleaned_content,
        "tags": sorted({t.strip() for t in tags if t and t.strip()}),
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


def index_note(note_id, *, revision=None, provider=None, force=False):
    if not settings.RAG_ENABLED:
        return "disabled"

    # Read the revision first. A concurrent edit invalidates even a partially read snapshot.
    state = NoteIndexState.objects.filter(note_id=note_id).first()
    if revision is not None and (state is None or str(state.revision) != str(revision)):
        return "superseded"

    if state is None:
        with transaction.atomic():
            if (
                not Note.objects.active()
                .select_for_update(of=("self",))
                .filter(pk=note_id, created_by__ai_enabled=True)
                .exists()
            ):
                return "skipped"
            state, created = NoteIndexState.objects.get_or_create(note_id=note_id)
            if not created:
                return "superseded"

    note = (
        Note.objects.prefetch_related("tags")
        .filter(pk=note_id, created_by__ai_enabled=True)
        .first()
    )
    if note is None or note.status != Note.Status.ACTIVE:
        return "skipped"
    tags = [
        tag.name for tag in note.tags.all() if tag.created_by_id == note.created_by_id
    ]
    current = NoteIndexState.objects.filter(pk=state.pk, revision=state.revision)
    try:
        provider = provider or get_embedding_provider()
        cleaned = strip_image_links(note.raw_content)
        digest = compute_note_index_hash(note.title, cleaned, tags, provider)
        if not force and digest == state.content_hash:
            if current.update(status=NoteIndexState.IndexStatus.INDEXED, last_error=""):
                return "up_to_date"
            return "superseded"

        chunks = chunk_markdown_note(
            title=note.title,
            raw_content=note.raw_content,
            cleaned_content=cleaned,
            tags=tags,
        )
        eligible = current.filter(
            note__created_by__ai_enabled=True, note__status=Note.Status.ACTIVE
        )
        vectors = provider.embed_documents(
            [chunk.contextual_text for chunk in chunks], can_continue=eligible.exists
        )
        if chunks and not vectors:
            return "superseded"
    except (EmbeddingConfigurationError, EmbeddingProviderError) as exc:
        current.exclude(status=NoteIndexState.IndexStatus.INDEXED).update(
            status=NoteIndexState.IndexStatus.FAILED, last_error=type(exc).__name__
        )
        raise

    return _replace_chunks(note, eligible, chunks, vectors, provider, digest)


@transaction.atomic
def _replace_chunks(note, eligible, chunks, vectors, provider, digest):
    # Lock in note -> state order only after the external API has returned.
    if not Note.objects.active().select_for_update().filter(pk=note.pk).exists():
        return "skipped"
    state_id = (
        eligible.select_for_update(of=("self",)).values_list("pk", flat=True).first()
    )
    if state_id is None:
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
    NoteIndexState.objects.filter(pk=state_id).update(
        status=NoteIndexState.IndexStatus.INDEXED,
        content_hash=digest,
        embedding_provider=provider.provider_name,
        embedding_model=provider.model_name,
        embedding_dimensions=provider.dimensions,
        index_version=CHUNKER_VERSION,
        last_error="",
        indexed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    return "indexed" if chunks else "indexed_empty"
