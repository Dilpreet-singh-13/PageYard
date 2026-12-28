"""Embedding provider factory."""

from django.conf import settings

from .base import (
    BaseEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)
from .gemini import GeminiEmbeddingProvider
from .openrouter import OpenAICompatibleEmbeddingProvider, OpenRouterEmbeddingProvider

_EMBEDDING_PROVIDERS = {
    "openrouter": OpenRouterEmbeddingProvider,
    "gemini": GeminiEmbeddingProvider,
    "openai_compatible": OpenAICompatibleEmbeddingProvider,
}


def get_embedding_provider() -> BaseEmbeddingProvider:
    """Instantiate the configured embedding provider from Django settings."""
    provider = _EMBEDDING_PROVIDERS.get(settings.EMBEDDING_PROVIDER)
    if provider is None:
        raise EmbeddingConfigurationError(
            f"Unknown EMBEDDING_PROVIDER '{settings.EMBEDDING_PROVIDER}'."
        )
    return provider(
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
