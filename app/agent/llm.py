from abc import ABC, abstractmethod
import time
from typing import TypeVar
from pydantic import BaseModel, ValidationError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import get_settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """Raised when an LLM request fails, hits rate limits, or returns malformed output."""


class TransientLLMError(LLMError):
    """Raised on transient rate-limit or server errors eligible for retry."""


class LLMProvider(ABC):
    """Abstract base class for configurable LLM providers."""

    @abstractmethod
    def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        system_instruction: str = "",
    ) -> T:
        """Generate a structured Pydantic response matching `schema`."""


class GeminiProvider(LLMProvider):
    """Google Gemini LLM provider using the official google-genai SDK."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        settings = get_settings()
        self.api_key = (api_key if api_key is not None else settings.gemini_api_key).strip()
        self.model = model or settings.llm_model
        if not self.api_key:
            raise LLMError(
                "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in your .env file."
            )

        from google import genai
        from google.genai import types

        self._client = genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(timeout=20000),
        )

    @retry(
        retry=retry_if_exception_type(TransientLLMError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        reraise=True,
    )
    def _call_model(self, prompt: str, schema: type[T], system_instruction: str):
        from google.genai import types
        from google.genai.errors import APIError

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.1,
        )
        if system_instruction:
            config.system_instruction = system_instruction

        start = time.monotonic()
        try:
            response = self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=config,
            )
        except APIError as exc:
            status = getattr(exc, "code", None)
            if status in (429, 500, 502, 503, 504):
                logger.warning("Transient Gemini API error (code=%s); retrying if attempts remain", status)
                raise TransientLLMError(f"Transient Gemini API error (code={status}).") from exc
            logger.error("Gemini API error (code=%s)", status)
            raise LLMError(f"Gemini API error (code={status}): {exc}") from exc
        except Exception as exc:
            logger.error("Unexpected LLM error: %s", type(exc).__name__)
            raise LLMError(f"Unexpected LLM request failure: {type(exc).__name__}") from exc

        elapsed_ms = int((time.monotonic() - start) * 1000)
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = getattr(usage, "prompt_token_count", None) if usage else None
        output_tokens = getattr(usage, "candidates_token_count", None) if usage else None
        logger.info(
            "Gemini API usage | model=%s | schema=%s | latency_ms=%d | prompt_tokens=%s | output_tokens=%s",
            self.model,
            schema.__name__,
            elapsed_ms,
            prompt_tokens,
            output_tokens,
        )
        return response

    def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        system_instruction: str = "",
    ) -> T:
        response = self._call_model(prompt, schema, system_instruction)
        raw_text = getattr(response, "text", None) or ""
        if not raw_text.strip():
            raise LLMError("LLM returned an empty response.")

        try:
            return schema.model_validate_json(raw_text)
        except ValidationError as exc:
            logger.warning("LLM returned malformed structured output for schema=%s", schema.__name__)
            raise LLMError("LLM response failed structured schema validation.") from exc


def get_llm_provider() -> LLMProvider:
    """Instantiate the configured LLM provider."""
    settings = get_settings()
    provider = settings.llm_provider.lower().strip()
    if provider == "gemini":
        return GeminiProvider()
    raise LLMError(f"Unsupported LLM provider: '{settings.llm_provider}'")
