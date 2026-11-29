from django.conf import settings
from django.utils.module_loading import import_string

from .base import (
    AIConfigurationError,
    AIProviderError as AIProviderError,
    BaseAIProvider,
)

_PROVIDERS = {
    "gemini": "notes.ai.providers.gemini.GeminiProvider",
    "openrouter": "notes.ai.providers.openrouter.OpenRouterProvider",
}


def get_ai_model() -> BaseAIProvider:
    path = _PROVIDERS.get(settings.AI_PROVIDER)
    if path is None:
        raise AIConfigurationError(f"Unknown AI provider '{settings.AI_PROVIDER}'.")
    return import_string(path)(
        model=settings.AI_MODEL, timeout=settings.AI_TIMEOUT_SECONDS
    )
