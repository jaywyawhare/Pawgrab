from __future__ import annotations

import asyncio
import importlib
import re
from bisect import bisect_right
from typing import Any

import structlog
from curl_cffi import requests

from pawgrab.ai.output import LLMNotConfiguredError, LLMPermanentError, api_error, check_required, drop_rejected_param, parse_reply
from pawgrab.ai.prompts import SYSTEM_PROMPT, build_extraction_prompt
from pawgrab.config import settings

logger = structlog.get_logger()
_JSON_SYSTEM_PROMPT = SYSTEM_PROMPT + "\n\nRespond ONLY with valid JSON."
_TIMEOUT_S = 120
_THINKING_TOKENS = 8_000
_ANTHROPIC_MAX_TOKENS = 21_333
_OLLAMA_CONTEXTS = (8_192, 16_384, 32_768)
_NON_LETTERS = re.compile(r"[^A-Za-z\s]")


def _token_ceiling(text: str) -> int:
    """Upper estimate of a prompt's tokens, counting each non-letter as one."""
    others = len(_NON_LETTERS.findall(text))
    return others + (len(text) - others) // 3


def _require(module: str, extra: str):
    """Import an optional provider SDK, or raise a clear install hint."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise LLMNotConfiguredError(f"The '{extra}' LLM provider requires an optional dependency. Install it with: pip install 'pawgrab[{extra}]'") from exc


class LLMProvider:
    max_prompt_chars = 100_000

    async def prompt_limit(self) -> int:
        """Characters of page and instructions that fit in one request."""
        return self.max_prompt_chars

    async def extract(self, content: str, prompt: str, schema_hint: dict | None = None, json_schema: dict | None = None) -> dict[str, Any]:
        raise NotImplementedError


class AnthropicProvider(LLMProvider):
    def __init__(self, api_key: str | None = None, model: str | None = None):
        self._api_key = api_key or settings.anthropic_api_key
        self._model = model or settings.anthropic_model
        self._client = None
        self._params: dict[str, Any] = {"max_tokens": min(settings.llm_max_output_tokens + _THINKING_TOKENS, _ANTHROPIC_MAX_TOKENS)}

    def _get_client(self):
        if self._client is None:
            if not self._api_key:
                raise LLMNotConfiguredError("No Anthropic API key configured (PAWGRAB_ANTHROPIC_API_KEY)")
            anthropic = _require("anthropic", "anthropic")
            self._client = anthropic.AsyncAnthropic(api_key=self._api_key, timeout=_TIMEOUT_S, max_retries=0)
        return self._client

    async def extract(self, content: str, prompt: str, schema_hint: dict | None = None, json_schema: dict | None = None) -> dict[str, Any]:
        user_message = build_extraction_prompt(content, prompt, json_schema or schema_hint, max_chars=self.max_prompt_chars)
        client = self._get_client()
        while True:
            try:
                response = await client.messages.create(
                    model=self._model,
                    system=_JSON_SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": user_message}],
                    **self._params,
                )
                break
            except Exception as exc:
                if drop_rejected_param(self._params, exc):
                    continue
                logger.error("anthropic_api_error", error=str(exc))
                raise api_error("Anthropic", exc) from exc
        if response.stop_reason == "refusal":
            raise LLMPermanentError("LLM refused the request")
        raw = "".join(block.text for block in response.content if isinstance(getattr(block, "text", None), str))
        parsed = parse_reply(raw, truncated=response.stop_reason == "max_tokens")
        check_required(parsed, json_schema)
        return parsed


class GeminiProvider(LLMProvider):
    def __init__(self, api_key: str | None = None, model: str | None = None):
        self._api_key = api_key or settings.gemini_api_key
        self._model = model or settings.gemini_model
        self._client = None

    def _get_client(self):
        if self._client is None:
            if not self._api_key:
                raise LLMNotConfiguredError("No Gemini API key configured (PAWGRAB_GEMINI_API_KEY)")
            genai = _require("google.genai", "gemini")
            self._client = genai.Client(api_key=self._api_key, vertexai=False, http_options={"timeout": _TIMEOUT_S * 1000})
        return self._client

    async def extract(self, content: str, prompt: str, schema_hint: dict | None = None, json_schema: dict | None = None) -> dict[str, Any]:
        user_message = build_extraction_prompt(content, prompt, json_schema or schema_hint, max_chars=self.max_prompt_chars)
        client = self._get_client()
        try:
            response = await client.aio.models.generate_content(
                model=self._model,
                contents=user_message,
                config={
                    "system_instruction": _JSON_SYSTEM_PROMPT,
                    "response_mime_type": "application/json",
                    "max_output_tokens": settings.llm_max_output_tokens + _THINKING_TOKENS,
                },
            )
        except Exception as exc:
            logger.error("gemini_api_error", error=str(exc))
            raise api_error("Gemini", exc) from exc
        candidate = response.candidates[0] if response.candidates else None
        finish = getattr(candidate.finish_reason, "name", "") if candidate else "BLOCKED"
        if finish in ("BLOCKED", "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"):
            raise LLMPermanentError(f"LLM refused the request: {finish.lower()}")
        parts = (candidate.content.parts if candidate.content else None) or []
        raw = "".join(part.text or "" for part in parts if not part.thought)
        parsed = parse_reply(raw, truncated=finish == "MAX_TOKENS")
        check_required(parsed, json_schema)
        return parsed


class OllamaProvider(LLMProvider):
    max_prompt_chars = 50_000

    def __init__(self, base_url: str | None = None, model: str | None = None):
        self._base_url = base_url or settings.ollama_base_url
        self._model = model or settings.ollama_model
        self._model_context: int | None = None

    async def _max_context(self) -> int:
        """Largest context to ask for: the model's own, capped for ordinary machines."""
        if self._model_context is None:
            try:
                async with requests.AsyncSession() as session:
                    resp = await session.post(f"{self._base_url.rstrip('/')}/api/show", json={"model": self._model}, timeout=10)
                info = resp.json().get("model_info") or {}
            except Exception as exc:
                logger.debug("ollama_show_failed", error=str(exc))
                return _OLLAMA_CONTEXTS[0]
            trained = next((v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int) and v > 0), _OLLAMA_CONTEXTS[0])
            self._model_context = min(trained, _OLLAMA_CONTEXTS[-1])
        return self._model_context

    @staticmethod
    def _split_context(context: int) -> tuple[int, int]:
        """Tokens of *context* for the prompt and for the reply."""
        reply = min(settings.llm_max_output_tokens, context // 2)
        return context - reply, reply

    async def prompt_limit(self) -> int:
        return min(self.max_prompt_chars, self._split_context(await self._max_context())[0] * 2)

    async def extract(self, content: str, prompt: str, schema_hint: dict | None = None, json_schema: dict | None = None) -> dict[str, Any]:
        schema = json_schema or schema_hint
        largest = await self._max_context()
        room, reply = self._split_context(largest)
        instructions = build_extraction_prompt("", prompt, schema)
        budget = room - _token_ceiling(_JSON_SYSTEM_PROMPT + instructions) - 100
        if budget <= 0:
            raise LLMPermanentError(f"The prompt and schema do not fit in the {largest}-token context of Ollama model {self._model}")
        fits = bisect_right(range(1, len(content) + 1), budget, key=lambda end: _token_ceiling(content[:end]))
        limit = self.max_prompt_chars if fits == len(content) else min(self.max_prompt_chars, len(instructions) + fits)
        user_message = build_extraction_prompt(content, prompt, schema, max_chars=limit)
        needed = _token_ceiling(_JSON_SYSTEM_PROMPT + user_message) + 100 + reply
        try:
            async with requests.AsyncSession() as session:
                resp = await session.post(
                    f"{self._base_url.rstrip('/')}/api/chat",
                    json={
                        "model": self._model,
                        "messages": [
                            {"role": "system", "content": _JSON_SYSTEM_PROMPT},
                            {"role": "user", "content": user_message},
                        ],
                        "format": json_schema or "json",
                        "stream": False,
                        "options": {
                            "temperature": 0,
                            "num_predict": reply,
                            "num_ctx": min(largest, next((size for size in _OLLAMA_CONTEXTS if size >= needed), largest)),
                        },
                    },
                    timeout=_TIMEOUT_S,
                )
            result = resp.json()
        except Exception as exc:
            logger.error("ollama_api_error", error=str(exc))
            raise RuntimeError(f"Ollama API error: {exc}") from exc
        if "error" in result:
            logger.error("ollama_api_error", error=str(result["error"])[:200])
            raise RuntimeError(f"Ollama API error: {result['error']}")
        parsed = parse_reply((result.get("message") or {}).get("content"), truncated=result.get("done_reason") == "length")
        check_required(parsed, json_schema)
        return parsed


class ResilientProvider(LLMProvider):
    def __init__(self, primary: LLMProvider, fallback: LLMProvider | None, max_retries: int):
        self._primary = primary
        self._fallback = fallback
        self._max_retries = max_retries
        self.max_prompt_chars = getattr(primary, "max_prompt_chars", LLMProvider.max_prompt_chars)

    async def prompt_limit(self) -> int:
        return await self._primary.prompt_limit()

    async def extract(self, content, prompt, schema_hint=None, json_schema=None):
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return await self._primary.extract(content, prompt, schema_hint, json_schema=json_schema)
            except Exception as exc:
                last_exc = exc
                logger.warning("llm_extract_attempt_failed", attempt=attempt + 1, error=str(exc))
                if isinstance(exc, LLMPermanentError):
                    break
                if attempt < self._max_retries:
                    await asyncio.sleep(min(2**attempt, 8))
        if self._fallback is not None:
            logger.info("llm_falling_back_to_secondary")
            try:
                return await self._fallback.extract(content, prompt, schema_hint, json_schema=json_schema)
            except LLMNotConfiguredError as exc:
                logger.warning("llm_fallback_not_configured", error=str(exc))
        raise last_exc if last_exc else RuntimeError("LLM extraction failed")


def _build_provider(provider: str) -> LLMProvider:
    if provider == "anthropic":
        return AnthropicProvider()
    if provider == "gemini":
        return GeminiProvider()
    if provider == "ollama":
        return OllamaProvider()
    from pawgrab.ai.openai_provider import OpenAIProvider

    return OpenAIProvider()


def get_llm_provider(provider: str | None = None) -> LLMProvider:
    """Get the configured LLM provider, wrapped with retry and fallback."""
    provider = provider or settings.llm_provider
    primary = _build_provider(provider)
    fallback = None
    fb = settings.llm_fallback_provider
    if fb and fb != provider:
        fallback = _build_provider(fb)
    if settings.llm_max_retries == 0 and fallback is None:
        return primary
    return ResilientProvider(primary, fallback, settings.llm_max_retries)
