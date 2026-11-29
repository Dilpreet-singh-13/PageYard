from abc import ABC, abstractmethod

from notes.ai.prompts import AIRequest


class AIConfigurationError(Exception):
    """Raised when the selected AI provider is not configured."""


class AIProviderError(Exception):
    """Raised when the provider fails or returns unusable output."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        self.status_code = status_code
        super().__init__(message)


class BaseAIProvider(ABC):
    provider_name: str

    def __init__(self, *, model: str, timeout: float) -> None:
        self.model_name = model
        self.timeout = timeout

    @abstractmethod
    def _generate(self, request: AIRequest) -> str:
        """Call the provider SDK and return raw text. May raise AIProviderError."""

    def generate_text(self, request: AIRequest) -> str:
        try:
            text = self._generate(request)
        except (AIProviderError, AIConfigurationError):
            raise
        except Exception as exc:
            raise AIProviderError(
                "The AI provider could not complete the request."
            ) from exc

        text = (text or "").strip()
        if not text:
            raise AIProviderError("The AI provider returned an empty response.")
        return text
