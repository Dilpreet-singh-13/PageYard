"""High-level EmbeddingService for batched document indexing and query vectors."""

from collections.abc import Callable

from django.conf import settings

from . import get_embedding_provider
from .base import BaseEmbeddingProvider, l2_normalize


def compute_centroid(
    vectors: list[list[float]],
    weights: list[int] | None = None,
) -> list[float] | None:
    """Compute a length-weighted, L2-normalized centroid vector for a note's chunks."""
    if not vectors:
        return None
    if weights is None:
        weights = [1] * len(vectors)
    if len(weights) != len(vectors):
        raise ValueError("weights must match vectors length.")

    dims = len(vectors[0])
    accum = [0.0] * dims
    total_weight = 0.0
    for vec, weight in zip(vectors, weights):
        w = float(max(1, weight))
        total_weight += w
        for idx, val in enumerate(vec):
            accum[idx] += val * w

    if total_weight <= 0.0:
        return None
    mean_vec = [v / total_weight for v in accum]
    return l2_normalize(mean_vec)


class EmbeddingService:
    """Service boundary for chunk/document and query vector generation."""

    def __init__(
        self,
        provider: BaseEmbeddingProvider | None = None,
        *,
        batch_size: int | None = None,
    ) -> None:
        self.provider = provider or get_embedding_provider()
        self.batch_size = batch_size or settings.EMBEDDING_BATCH_SIZE

    @property
    def provider_name(self) -> str:
        return self.provider.provider_name

    @property
    def model_name(self) -> str:
        return self.provider.model_name

    @property
    def dimensions(self) -> int:
        return self.provider.dimensions

    def embed_documents(
        self, texts: list[str], *, can_continue: Callable[[], bool] | None = None
    ) -> list[list[float]]:
        """Embed document chunks in configured batches."""
        if not texts:
            return []
        results: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            if can_continue and not can_continue():
                return []
            batch = texts[start : start + self.batch_size]
            results.extend(self.provider.embed_texts(batch, is_query=False))
        return results

    def embed_query(self, query: str) -> list[float]:
        """Embed a single user search query."""
        cleaned = (query or "").strip()
        if not cleaned:
            raise ValueError("Cannot embed an empty query.")
        return self.provider.embed_texts([cleaned], is_query=True)[0]
