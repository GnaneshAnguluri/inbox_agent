from abc import ABC, abstractmethod
import time
from typing import Any, TypeVar
import httpx
from pydantic import BaseModel, ValidationError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from app.config import get_settings
from app.security import kill_switch
from app.utils.logger import get_logger
from app.utils.tracer import get_tracer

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
        media_parts: list[dict[str, Any]] | None = None,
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
        wait=wait_exponential_jitter(initial=1, max=10, jitter=2),
        reraise=True,
    )
    def _call_model(
        self,
        prompt: str,
        schema: type[T],
        system_instruction: str,
        media_parts: list[dict[str, Any]] | None = None,
    ):
        from google.genai import types
        from google.genai.errors import APIError

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.1,
        )
        if system_instruction:
            config.system_instruction = system_instruction

        contents: Any = prompt
        if media_parts:
            parts: list[Any] = [prompt]
            for item in media_parts:
                raw_data = item.get("data")
                mime_type = item.get("mime_type")
                if isinstance(raw_data, (bytes, bytearray)) and mime_type:
                    parts.append(types.Part.from_bytes(data=bytes(raw_data), mime_type=mime_type))
            contents = parts

        start = time.monotonic()
        kill_switch.check("llm")
        try:
            response = self._client.models.generate_content(
                model=self.model,
                contents=contents,
                config=config,
            )
        except APIError as exc:
            status = getattr(exc, "code", None)
            if status in (429, 500, 502, 503, 504):
                logger.warning("Transient Gemini API error (code=%s); retrying if attempts remain", status)
                raise TransientLLMError(f"Transient Gemini API error (code={status}).") from exc
            logger.error("Gemini API error (code=%s)", status)
            raise LLMError(f"Gemini API error (code={status}): {exc}") from exc
        except (TimeoutError, ConnectionError, httpx.HTTPError) as exc:
            logger.warning("Transient network error (%s); retrying if attempts remain", type(exc).__name__)
            raise TransientLLMError(f"Transient network error: {type(exc).__name__}") from exc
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
        get_tracer().emit(
            "llm_call",
            schema=schema.__name__,
            model=self.model,
            latency_ms=elapsed_ms,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
        )
        return response

    def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        system_instruction: str = "",
        media_parts: list[dict[str, Any]] | None = None,
    ) -> T:
        last_exc: Exception | None = None
        for attempt in range(2):
            response = self._call_model(prompt, schema, system_instruction, media_parts=media_parts)
            raw_text = getattr(response, "text", None) or ""
            if not raw_text.strip():
                last_exc = LLMError("LLM returned an empty response.")
                continue
            try:
                return schema.model_validate_json(raw_text)
            except ValidationError as exc:
                logger.warning("Malformed structured output (attempt %d/2) for schema=%s", attempt + 1, schema.__name__)
                last_exc = exc
        raise LLMError("LLM response failed structured schema validation.") from last_exc


def get_llm_provider() -> LLMProvider:
    """Instantiate the configured LLM provider."""
    settings = get_settings()
    provider = settings.llm_provider.lower().strip()
    if provider == "gemini":
        return GeminiProvider()
    raise LLMError(f"Unsupported LLM provider: '{settings.llm_provider}'")
