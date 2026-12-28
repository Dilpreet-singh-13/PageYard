"""Owner-scoped retrieval for saved notes."""

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F
from django.db.models.functions import Substr
from pgvector.django import CosineDistance

from notes.models import Note, NoteIndexState, Tag

from .chunker import strip_image_links
from .constants import CHUNKER_VERSION
from .embeddings import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    get_embedding_provider,
)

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

    @property
    def cost(self):
        return len(self.title) + len(self.heading) + len(self.text) + 64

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
        source = Source(str(pk), title, text, updated.isoformat())
        cost += source.cost
        if length >= BYPASS_LIMIT or cost > SOURCE_BUDGET:
            return None
        sources.append(source)
    return sources


def fuse(*rankings):
    scores = Counter()
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=lambda key: (-scores[key], str(key)))


def hybrid_search(chunks, query, notice=""):
    search = SearchQuery(query, search_type="websearch")
    lexical = list(
        chunks.filter(search_vector=search)
        .annotate(rank=SearchRank(F("search_vector"), search))
        .order_by("-rank", "pk")
        .values_list("pk", flat=True)[:20]
    )
    semantic = []
    try:
        vector = get_embedding_provider().embed_query(query)
    except (EmbeddingConfigurationError, EmbeddingProviderError):
        notice = (
            notice + " Semantic search is unavailable. Used keyword matches only."
        ).strip()
    else:
        distances = (
            chunks.annotate(distance=CosineDistance("embedding", vector))
            .order_by("distance", "pk")
            .values_list("pk", "distance")[:20]
        )
        semantic = [pk for pk, distance in distances if distance <= MAX_DISTANCE]

    order = fuse(lexical, semantic)
    rows = chunks.filter(pk__in=order).values_list(
        "pk",
        "note_id",
        "note__title",
        "content",
        "note__updated_at",
        "heading_path",
        "heading_slug",
    )
    candidates = {
        pk: Source(str(note_id), title, content, updated.isoformat(), heading, slug)
        for pk, note_id, title, content, updated, heading, slug in rows
    }
    # A concurrent reindex may have removed a candidate since the ranking queries.
    ranked = [candidates[pk] for pk in order if pk in candidates]
    return Result(_pack_sources(ranked), notice=notice)


def _pack_sources(ranked: list[Source]) -> list[Source]:
    counts = Counter()
    sources = []
    remaining = SOURCE_BUDGET
    cap = 8 if len({source.note_id for source in ranked}) == 1 else 3
    for source in ranked:
        if counts[source.note_id] >= cap or source.cost > remaining:
            continue
        sources.append(source)
        counts[source.note_id] += 1
        remaining -= source.cost
        if len(sources) == 8:
            break
    return sources
