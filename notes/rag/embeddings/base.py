"""Base classes, normalization helpers, and errors for embedding providers."""

import math
from abc import ABC, abstractmethod
from collections.abc import Callable

from django.conf import settings


class EmbeddingConfigurationError(Exception):
    """Raised when the configured embedding provider is missing credentials or invalid."""


class EmbeddingProviderError(Exception):
    """Raised when an embedding API request fails or returns unusable vectors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        retryable: bool = False,
    ) -> None:
        self.status_code = status_code
        self.retryable = retryable
        super().__init__(message)


def l2_normalize(vector: list[float]) -> list[float]:
    """Return an L2-normalized copy of *vector*, validating finite non-zero values."""
    if not vector:
        raise EmbeddingProviderError("Embedding provider returned an empty vector.")
    floats: list[float] = []
    sq_sum = 0.0
    for val in vector:
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            raise EmbeddingProviderError(
                "Embedding vector contained non-numeric values."
            )
        fval = float(val)
        if not math.isfinite(fval):
            raise EmbeddingProviderError(
                "Embedding vector contained non-finite values."
            )
        floats.append(fval)
        sq_sum += fval * fval
    norm = math.sqrt(sq_sum)
    if norm <= 0.0:
        raise EmbeddingProviderError("Embedding vector has zero norm.")
    return [v / norm for v in floats]


class BaseEmbeddingProvider(ABC):
    """Abstract base for text embedding providers."""

    provider_name: str
    supports_truncation = False

    def __init__(
        self,
        *,
        model: str,
        dimensions: int,
        timeout: float,
        api_key: str = "",
        base_url: str = "",
    ) -> None:
        self.model_name = model
        self.dimensions = dimensions
        self.timeout = timeout
        self.api_key = api_key
        self.base_url = base_url

    def embed_documents(
        self, texts: list[str], *, can_continue: Callable[[], bool] | None = None
    ) -> list[list[float]]:
        """Embed document chunks in configured batches."""
        if not texts:
            return []
        batch_size = settings.EMBEDDING_BATCH_SIZE
        results: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            if can_continue and not can_continue():
                return []
            batch = texts[start : start + batch_size]
            results.extend(self.embed_texts(batch, is_query=False))
        return results

    def embed_query(self, query: str) -> list[float]:
        """Embed a single user search query."""
        cleaned = (query or "").strip()
        if not cleaned:
            raise ValueError("Cannot embed an empty query.")
        return self.embed_texts([cleaned], is_query=True)[0]

    @abstractmethod
    def _embed_batch(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        """Call the provider SDK/API for one batch and return raw float vectors."""

    def embed_texts(
        self, texts: list[str], *, is_query: bool = False
    ) -> list[list[float]]:
        """Embed a non-empty batch of texts and normalize/truncate to target dimensions."""
        if not texts:
            return []
        try:
            raw_vectors = self._embed_batch(texts, is_query=is_query)
        except (EmbeddingConfigurationError, EmbeddingProviderError):
            raise
        except Exception as exc:
            raise EmbeddingProviderError(
                "The embedding provider could not complete the request.",
                retryable=True,
            ) from exc

        if len(raw_vectors) != len(texts):
            raise EmbeddingProviderError(
                f"Expected {len(texts)} embedding(s), received {len(raw_vectors)}."
            )

        normalized: list[list[float]] = []
        for vec in raw_vectors:
            if not isinstance(vec, (tuple, list)):
                raise EmbeddingProviderError("Invalid embedding vector.")
            if len(vec) != self.dimensions and not (
                self.supports_truncation and len(vec) > self.dimensions
            ):
                raise EmbeddingProviderError(
                    f"Embedding model '{self.model_name}' returned {len(vec)} dimensions, "
                    f"expected EMBEDDING_DIMENSIONS={self.dimensions}."
                )
            # Matryoshka-compatible truncation (e.g. Nemotron 4096 -> 768) followed by L2 norm.
            truncated = vec[: self.dimensions] if len(vec) > self.dimensions else vec
            normalized.append(l2_normalize(truncated))
        return normalized
