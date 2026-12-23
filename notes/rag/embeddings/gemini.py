"""Google Gemini embedding provider using google-genai."""

import httpx2
from django.conf import settings
from google import genai
from google.genai import types

from .base import (
    BaseEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    """Gemini Embeddings API adapter supporting asymmetric retrieval task types."""

    provider_name = "gemini"

    def _embed_batch(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        api_key = self.api_key or settings.GEMINI_API_KEY
        if not api_key:
            raise EmbeddingConfigurationError(
                "Gemini embedding API key is not configured."
            )

        config = types.EmbedContentConfig(output_dimensionality=self.dimensions)
        if self.model_name.removeprefix("models/") == "gemini-embedding-2":
            # Plain lists of strings can produce a single pooled vector in Embedding 2.
            contents = []
            for text in texts:
                if is_query:
                    formatted = f"task: question answering | query: {text}"
                else:
                    header, sep, body = text.partition("\n\n")
                    title = header.removeprefix("Note: ") if sep else "none"
                    formatted = f"title: {title} | text: {body if sep else text}"
                contents.append(
                    types.Content(parts=[types.Part.from_text(text=formatted)])
                )
        else:
            config.task_type = "RETRIEVAL_QUERY" if is_query else "RETRIEVAL_DOCUMENT"
            contents = texts
        try:
            with genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=int(self.timeout * 1000),
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            ) as client:
                response = client.models.embed_content(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                )
        except httpx2.TimeoutException as exc:
            raise EmbeddingProviderError(
                "Gemini embedding request timed out.",
                status_code=504,
                retryable=True,
            ) from exc
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (401, 403):
                raise EmbeddingConfigurationError(
                    "Gemini embedding authentication failed."
                ) from exc
            if status_code in (429, 503) or (
                isinstance(status_code, int) and status_code >= 500
            ):
                raise EmbeddingProviderError(
                    "Gemini embedding service is temporarily unavailable.",
                    status_code=status_code,
                    retryable=True,
                ) from exc
            raise EmbeddingProviderError(
                "Gemini rejected the embedding request.", retryable=status_code is None
            ) from exc

        embeddings = getattr(response, "embeddings", None) or []
        return [list(getattr(item, "values", []) or []) for item in embeddings]
