"""Embedding provider factory."""

from django.conf import settings
from django.utils.module_loading import import_string

from .base import (
    BaseEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)

_EMBEDDING_PROVIDERS = {
    "openrouter": "notes.rag.embeddings.openrouter.OpenRouterEmbeddingProvider",
    "gemini": "notes.rag.embeddings.gemini.GeminiEmbeddingProvider",
    "openai_compatible": "notes.rag.embeddings.openrouter.OpenAICompatibleEmbeddingProvider",
}


def get_embedding_provider() -> BaseEmbeddingProvider:
    """Instantiate the configured embedding provider from Django settings."""
    path = _EMBEDDING_PROVIDERS.get(settings.EMBEDDING_PROVIDER)
    if path is None:
        raise EmbeddingConfigurationError(
            f"Unknown EMBEDDING_PROVIDER '{settings.EMBEDDING_PROVIDER}'."
        )
    return import_string(path)(
        model=settings.EMBEDDING_MODEL,
        dimensions=settings.EMBEDDING_DIMENSIONS,
        timeout=settings.EMBEDDING_TIMEOUT_SECONDS,
        api_key=settings.EMBEDDING_API_KEY,
        base_url=settings.EMBEDDING_BASE_URL,
    )


__all__ = [
    "BaseEmbeddingProvider",
    "EmbeddingConfigurationError",
    "EmbeddingProviderError",
    "get_embedding_provider",
]
