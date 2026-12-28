"""OpenAI-compatible and OpenRouter embedding provider implementations."""

import httpx2
from django.conf import settings

from .base import (
    BaseEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)


def _resolve_embeddings_url(base_url: str, default_url: str) -> str:
    url = (base_url or default_url).strip().rstrip("/")
    if not url.endswith("/embeddings"):
        url = f"{url}/embeddings"
    return url


class OpenAICompatibleEmbeddingProvider(BaseEmbeddingProvider):
    """Calls any OpenAI-compatible POST /embeddings endpoint via httpx2."""

    provider_name = "openai_compatible"
    default_url = ""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._send_dimensions = True
        self.supports_truncation = (
            self.model_name.split(":")[0] == "nvidia/nemotron-3.5-embed-8b"
        )

    def _effective_api_key(self) -> str:
        return self.api_key

    def _effective_url(self) -> str:
        url = _resolve_embeddings_url(self.base_url, self.default_url)
        if not (self.base_url or self.default_url):
            raise EmbeddingConfigurationError(
                "EMBEDDING_BASE_URL must be set for openai_compatible embeddings."
            )
        return url

    def _prepare_texts(self, texts: list[str], *, is_query: bool) -> list[str]:
        # Nemotron embedding models use asymmetric query:/passage: prefixes when
        # called through OpenRouter's /v1/embeddings schema (which omits input_type).
        if "nemotron" in self.model_name.lower():
            prefix = "query: " if is_query else "passage: "
            return [
                t if t.startswith(("query: ", "passage: ")) else f"{prefix}{t}"
                for t in texts
            ]
        return texts

    def _post_embeddings(self, url: str, api_key: str, payload: dict) -> dict:
        try:
            with httpx2.Client(timeout=self.timeout) as client:
                response = client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                return response.json()
        except httpx2.TimeoutException as exc:
            raise EmbeddingProviderError(
                "The embedding provider timed out.",
                status_code=504,
                retryable=True,
            ) from exc
        except httpx2.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in (401, 403):
                raise EmbeddingConfigurationError(
                    f"{self.provider_name} embedding authentication failed."
                ) from exc
            if status_code == 402:
                raise EmbeddingConfigurationError(
                    f"{self.provider_name} insufficient credits or spend limit reached."
                ) from exc
            if status_code == 429:
                raise EmbeddingProviderError(
                    f"{self.provider_name} rate limited the embedding request.",
                    status_code=429,
                    retryable=True,
                ) from exc
            if status_code >= 500:
                raise EmbeddingProviderError(
                    f"{self.provider_name} embedding service is temporarily unavailable.",
                    status_code=503,
                    retryable=True,
                ) from exc
            raise EmbeddingProviderError(
                f"{self.provider_name} rejected the embedding request (HTTP {status_code}).",
                status_code=status_code,
                retryable=False,
            ) from exc
        except httpx2.RequestError as exc:
            raise EmbeddingProviderError(
                f"Network error contacting {self.provider_name} embeddings.",
                status_code=503,
                retryable=True,
            ) from exc

    def _embed_batch(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        api_key = self._effective_api_key()
        if not api_key:
            raise EmbeddingConfigurationError(
                f"{self.provider_name} embedding API key is not configured."
            )
        url = self._effective_url()
        prepared = self._prepare_texts(texts, is_query=is_query)

        payload: dict = {
            "model": self.model_name,
            "input": prepared,
            "encoding_format": "float",
        }
        if self._send_dimensions:
            payload["dimensions"] = self.dimensions

        try:
            data = self._post_embeddings(url, api_key, payload)
        except EmbeddingProviderError as exc:
            # Some OpenAI-compatible backends return HTTP 400 when 'dimensions' is unsupported;
            # retry once without it and rely on local MRL truncation + L2 normalization.
            if (
                self.supports_truncation
                and exc.status_code == 400
                and "dimensions" in payload
            ):
                self._send_dimensions = False
                retry_payload = {k: v for k, v in payload.items() if k != "dimensions"}
                data = self._post_embeddings(url, api_key, retry_payload)
            else:
                raise

        try:
            items = sorted(data["data"], key=lambda item: item["index"])
            if [item["index"] for item in items] != list(range(len(texts))):
                raise EmbeddingProviderError(
                    "Embedding response indices do not match the batch."
                )
            return [item["embedding"] for item in items]
        except (KeyError, TypeError) as exc:
            raise EmbeddingProviderError(
                f"{self.provider_name} returned an invalid embedding response."
            ) from exc


class OpenRouterEmbeddingProvider(OpenAICompatibleEmbeddingProvider):
    """OpenRouter Embeddings API adapter (e.g. nvidia/nemotron-3.5-embed-8b:free)."""

    provider_name = "openrouter"
    default_url = "https://openrouter.ai/api/v1/embeddings"

    def _effective_api_key(self) -> str:
        return self.api_key or settings.OPENROUTER_API_KEY
