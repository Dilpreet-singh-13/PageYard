"""Owner-scoped retrieval for saved notes."""

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F
from django.db.models.functions import Substr
from pgvector.django import CosineDistance

from notes.models import Note, NoteChunk, NoteIndexState, Tag

from .chunker import strip_image_links
from .constants import CHUNKER_VERSION
from .embeddings import EmbeddingConfigurationError, EmbeddingProviderError
from .embeddings.service import EmbeddingService

BYPASS_LIMIT = 25_000
SOURCE_BUDGET = 28_000
MAX_DISTANCE = 0.55


class InvalidScope(ValueError):
    pass


def validate_scope(user, data):
    if not isinstance(data, dict) or data.keys() - {
        "note_ids",
        "tag_ids",
        "starred_only",
    }:
        raise InvalidScope
    scope = {"starred_only": data.get("starred_only", False)}
    if not isinstance(scope["starred_only"], bool):
        raise InvalidScope
    for key, queryset in (
        ("note_ids", Note.objects.by_user(user).active()),
        ("tag_ids", Tag.objects.filter(created_by=user)),
    ):
        values = data.get(key, [])
        if not isinstance(values, list) or len(values) > 50:
            raise InvalidScope
        try:
            ids = sorted({str(UUID(value)) for value in values})
        except (TypeError, ValueError, AttributeError) as exc:
            raise InvalidScope from exc
        if ids and queryset.filter(pk__in=ids).count() != len(ids):
            raise InvalidScope
        scope[key] = ids
    return scope


def scoped_notes(user, scope):
    notes = Note.objects.by_user(user).active()
    if scope.get("note_ids"):
        notes = notes.filter(pk__in=scope["note_ids"])
    if scope.get("tag_ids"):
        tags = Tag.objects.filter(created_by=user, pk__in=scope["tag_ids"])
        notes = notes.filter(pk__in=tags.values("notes"))
    if scope.get("starred_only"):
        notes = notes.filter(is_starred=True)
    return notes


def indexed_notes(notes):
    return notes.filter(
        index_state__status=NoteIndexState.IndexStatus.INDEXED,
        index_state__embedding_provider=settings.EMBEDDING_PROVIDER,
        index_state__embedding_model=settings.EMBEDDING_MODEL,
        index_state__embedding_dimensions=settings.EMBEDDING_DIMENSIONS,
        index_state__index_version=CHUNKER_VERSION,
    )


@dataclass(frozen=True)
class Source:
    note_id: str
    title: str
    text: str
    version: str
    heading: str = ""
    slug: str = ""

    def reference(self):
        return {
            "note_id": self.note_id,
            "version": self.version,
            "heading": self.heading,
            "slug": self.slug,
        }


@dataclass
class Result:
    sources: list[Source]
    bypassed: bool = False
    notice: str = ""


def full_notes(notes):
    # Limit raw reads even if a filter selects thousands of image-only notes.
    rows = (
        notes.order_by("pk")
        .annotate(body=Substr("raw_content", 1, 100001))
        .values_list("id", "title", "body", "updated_at")[:101]
    )
    sources = []
    length = cost = 0
    for i, (pk, title, body, updated) in enumerate(rows.iterator(chunk_size=4)):
        if i == 100 or len(body) > 100000:
            return None
        text = strip_image_links(body)
        if not text:
            continue
        length += len(text)
        cost += len(title) + len(text) + 64
        if length >= BYPASS_LIMIT or cost > SOURCE_BUDGET:
            return None
        sources.append(Source(str(pk), title, text, updated.isoformat()))
    return sources


def fuse(*rankings):
    scores = Counter()
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], str(key)))


def retrieve(user, scope, question, rewrite=None):
    notes = scoped_notes(user, scope)
    if any(scope.values()):
        sources = full_notes(notes)
        if sources is not None:
            return Result(sources, bypassed=True)
    ready = indexed_notes(notes)
    partial = notes.exclude(pk__in=ready.values("pk")).exists()
    notice = (
        "Some notes are still waiting for indexing or need a retry." if partial else ""
    )
    chunks = NoteChunk.objects.filter(note_id__in=ready.values("pk"))
    if not chunks.exists():
        return Result([], notice=notice)
    query = rewrite() if rewrite else question
    user.refresh_from_db(fields=["ai_enabled"])
    if not user.ai_enabled:
        return Result([])
    search = SearchQuery(query, search_type="websearch")
    lexical = list(
        chunks.filter(search_vector=search)
        .annotate(rank=SearchRank(F("search_vector"), search))
        .order_by("-rank", "pk")
        .values_list("pk", flat=True)[:20]
    )
    semantic = []
    try:
        vector = EmbeddingService().embed_query(query)
    except (EmbeddingConfigurationError, EmbeddingProviderError):
        notice = (
            notice + " Semantic search is unavailable. Used keyword matches only."
        ).strip()
    else:
        # Exact ordering prevents a global approximate scan starving a small user's scope.
        distances = (
            chunks.annotate(distance=CosineDistance("embedding", vector))
            .order_by(F("distance") + 0.0, "pk")
            .values_list("pk", "distance")[:20]
        )
        semantic = [pk for pk, distance in distances if distance <= MAX_DISTANCE]

    order = fuse(lexical, semantic)
    candidates = {
        row["pk"]: row
        for row in chunks.filter(pk__in=order).values(
            "pk",
            "note_id",
            "note__title",
            "note__updated_at",
            "content",
            "heading_path",
            "heading_slug",
        )
    }
    counts = Counter()
    sources = []
    remaining = SOURCE_BUDGET
    cap = 8 if len({row["note_id"] for row in candidates.values()}) == 1 else 3
    for pk in order:
        row = candidates.get(pk)
        if not row or counts[row["note_id"]] >= cap:
            continue
        cost = (
            len(row["content"])
            + len(row["heading_path"])
            + len(row["note__title"])
            + 64
        )
        if cost > remaining:
            continue
        sources.append(
            Source(
                str(row["note_id"]),
                row["note__title"],
                row["content"],
                row["note__updated_at"].isoformat(),
                row["heading_path"],
                row["heading_slug"],
            )
        )
        counts[row["note_id"]] += 1
        remaining -= cost
        if len(sources) == 8:
            break
    return Result(sources, notice=notice)
