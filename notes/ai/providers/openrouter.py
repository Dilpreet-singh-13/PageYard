import httpx2
from django.conf import settings

from notes.ai.prompts import AIRequest

from .base import AIConfigurationError, AIProviderError, BaseAIProvider


class OpenRouterProvider(BaseAIProvider):
    provider_name = "openrouter"
    api_url = "https://openrouter.ai/api/v1/chat/completions"

    def _generate(self, request: AIRequest) -> str:
        if not settings.OPENROUTER_API_KEY:
            raise AIConfigurationError("OpenRouter is not configured.")

        payload = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": request.system_instruction},
                {"role": "user", "content": request.input_text},
            ],
            "max_tokens": request.max_output_tokens,
            "reasoning_effort": request.reasoning_effort,
        }
        try:
            with httpx2.Client(timeout=self.timeout) as client:
                response = client.post(
                    self.api_url,
                    headers={
                        "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
        except httpx2.TimeoutException as exc:
            raise AIProviderError(
                "The AI provider did not respond in time. Try again later.",
                status_code=504,
            ) from exc
        except httpx2.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in (401, 403):
                raise AIConfigurationError("OpenRouter authentication failed.") from exc
            if status_code == 429:
                raise AIProviderError(
                    "OpenRouter is temporarily rate limiting requests. Try again shortly.",
                    status_code=503,
                ) from exc
            if status_code == 404:
                raise AIProviderError(
                    f"OpenRouter has no available endpoint for model '{self.model_name}'. "
                    "Check the model ID and its availability.",
                    status_code=503,
                ) from exc
            if status_code >= 500:
                raise AIProviderError(
                    "OpenRouter is temporarily unavailable. Try again shortly.",
                    status_code=503,
                ) from exc
            raise AIProviderError(
                "OpenRouter rejected the request. Check the provider configuration.",
                status_code=502,
            ) from exc

        data = response.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIProviderError("OpenRouter returned an invalid response.") from exc
        if not isinstance(content, str):
            raise AIProviderError("OpenRouter returned an invalid response.")
        return content
