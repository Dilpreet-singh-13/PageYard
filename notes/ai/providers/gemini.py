import httpx2
from django.conf import settings
from google import genai
from google.genai import types

from notes.ai.prompts import AIRequest

from .base import AIConfigurationError, AIProviderError, BaseAIProvider


class GeminiProvider(BaseAIProvider):
    provider_name = "gemini"

    def _generate(self, request: AIRequest) -> str:
        if not settings.GEMINI_API_KEY:
            raise AIConfigurationError("Gemini is not configured.")
        try:
            with genai.Client(
                api_key=settings.GEMINI_API_KEY,
                # one attempt: SDK backoff would turn a 503 into a browser timeout
                http_options=types.HttpOptions(
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            ) as client:
                interaction = client.interactions.create(
                    model=self.model_name,
                    system_instruction=request.system_instruction,
                    input=request.input_text,
                    generation_config={
                        "thinking_level": request.reasoning_effort,
                        "max_output_tokens": request.max_output_tokens,
                    },
                    store=False,
                    stream=False,
                    timeout=self.timeout,
                )
        except httpx2.TimeoutException as exc:
            raise AIProviderError(
                "The AI provider did not respond in time. Try again later.",
                status_code=504,
            ) from exc
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 503:
                raise AIProviderError(
                    "Gemini is temporarily unavailable. Try again shortly.",
                    status_code=503,
                ) from exc
            raise
        return interaction.output_text
