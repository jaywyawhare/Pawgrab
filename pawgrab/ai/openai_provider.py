from __future__ import annotations

from typing import Any

import structlog
from openai import AsyncOpenAI, OpenAIError

from pawgrab.ai.output import LLMNotConfiguredError, LLMPermanentError, api_error, check_required, drop_rejected_param, parse_reply, strict_compatible
from pawgrab.ai.prompts import SYSTEM_PROMPT, build_extraction_prompt
from pawgrab.ai.providers import LLMProvider
from pawgrab.config import settings

logger = structlog.get_logger()


class OpenAIProvider(LLMProvider):
    def __init__(self, api_key: str | None = None, model: str | None = None):
        self._api_key = api_key or settings.openai_api_key
        self._model = model or settings.openai_model
        self._client = None
        self._params: dict[str, Any] = {"temperature": 0, "max_tokens": settings.llm_max_output_tokens}

    def _get_client(self):
        if self._client is None:
            base_url = settings.openai_base_url or None
            if not self._api_key and not base_url:
                raise LLMNotConfiguredError("No OpenAI API key configured (PAWGRAB_OPENAI_API_KEY)")
            self._client = AsyncOpenAI(api_key=self._api_key or "unused", base_url=base_url, max_retries=0)
        return self._client

    async def _complete(self, **kwargs):
        while True:
            try:
                return await self._get_client().chat.completions.create(model=self._model, timeout=60, **self._params, **kwargs)
            except OpenAIError as exc:
                if drop_rejected_param(self._params, exc):
                    continue
                logger.error("openai_api_error", error=str(exc), status=getattr(exc, "status_code", None))
                raise api_error("LLM", exc) from exc

    async def extract(
        self,
        content: str,
        prompt: str,
        schema_hint: dict[str, Any] | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if json_schema:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "extraction_result",
                    "strict": strict_compatible(json_schema),
                    "schema": json_schema,
                },
            }
        else:
            response_format = {"type": "json_object"}
        response = await self._complete(
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_extraction_prompt(content, prompt, schema_hint, max_chars=self.max_prompt_chars)},
            ],
            response_format=response_format,
        )

        usage = getattr(response, "usage", None)
        if usage is not None:
            logger.info(
                "llm_usage",
                model=self._model,
                prompt_tokens=getattr(usage, "prompt_tokens", None),
                completion_tokens=getattr(usage, "completion_tokens", None),
            )
        if not response.choices:
            raise RuntimeError("LLM returned no choices")
        choice = response.choices[0]
        refusal = getattr(choice.message, "refusal", None)
        if isinstance(refusal, str) and refusal or choice.finish_reason == "content_filter":
            raise LLMPermanentError(f"LLM refused the request: {refusal or 'content filter'}")
        parsed = parse_reply(choice.message.content, truncated=choice.finish_reason == "length")
        check_required(parsed, json_schema)
        return parsed
