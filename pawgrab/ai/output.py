from __future__ import annotations

import json
import re
from typing import Any

import orjson
from jsonschema.exceptions import best_match

from pawgrab.ai.schema_check import bounded_validator

NOT_CONFIGURED = "LLM provider unavailable: configure PAWGRAB_OPENAI_API_KEY (or another provider)"
_FENCE_RE = re.compile(r"^```\w*\s*\n(.*?)\n?\s*```$", re.DOTALL)
_PERMANENT_STATUS = frozenset({400, 401, 403, 404, 405, 413, 422})


class LLMPermanentError(RuntimeError):
    pass


class LLMNotConfiguredError(LLMPermanentError):
    pass


def api_error(provider: str, exc: Exception) -> RuntimeError:
    """Wrap an SDK exception, marking whether a retry can help."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    kind = LLMNotConfiguredError if status == 401 else LLMPermanentError if status in _PERMANENT_STATUS else RuntimeError
    return kind(f"{provider} refused the configured API key" if status == 401 else f"{provider} API error: {exc}")


def drop_rejected_param(params: dict[str, Any], exc: Exception) -> bool:
    """Adjust *params* for a model that refused ``temperature`` or ``max_tokens``.
    @return bool - whether the call is worth repeating
    """
    if getattr(exc, "status_code", None) != 400:
        return False
    message = str(exc)
    if "max_completion_tokens" in message and "max_tokens" in params:
        params["max_completion_tokens"] = params.pop("max_tokens")
        return True
    if "temperature" in message and "temperature" in params:
        del params["temperature"]
        return True
    return False


def parse_reply(raw: str | None, *, truncated: bool = False) -> Any:
    """Parse a reply into a dict or list, tolerating a Markdown fence or prose around the object."""
    text = (raw or "").strip()
    try:
        data = orjson.loads(text)
    except orjson.JSONDecodeError:
        if truncated:
            raise LLMPermanentError("LLM output was cut off at the token limit; raise PAWGRAB_LLM_MAX_OUTPUT_TOKENS or extract less") from None
        data = _salvage(text)
    if not isinstance(data, (dict, list)):
        raise RuntimeError("LLM returned an empty response" if not text else "LLM returned invalid JSON")
    return data


def _salvage(text: str) -> Any:
    fenced = _FENCE_RE.match(text)
    try:
        if fenced:
            return orjson.loads(fenced.group(1))
        return json.JSONDecoder().raw_decode(text, text.index("{"))[0]
    except ValueError:
        return None


def check_required(data: Any, schema: dict[str, Any] | None) -> None:
    """Raise when a reply misses the schema's root type or top-level required keys."""
    if not schema or schema.get("type") != "object":
        return
    if not isinstance(data, dict):
        raise RuntimeError("LLM output is not an object")
    missing = [k for k in schema.get("required", []) if k not in data]
    if missing:
        raise RuntimeError(f"LLM output missing required fields: {missing}")


def schema_error(data: Any, schema: dict[str, Any]) -> str | None:
    """First JSON Schema violation, or None. Never fetches a ``$ref``."""
    try:
        error = best_match(bounded_validator(schema).iter_errors(data))
        return error.message if error else None
    except Exception as exc:
        return getattr(exc, "message", None) or str(exc) or type(exc).__name__


def strict_compatible(schema: Any) -> bool:
    """Whether OpenAI's strict mode accepts *schema*: every object closed, every property required."""
    if isinstance(schema, list):
        return all(strict_compatible(item) for item in schema)
    if not isinstance(schema, dict):
        return True
    properties = schema.get("properties")
    if schema.get("type") == "object" or isinstance(properties, dict):
        if schema.get("additionalProperties") is not False or set(schema.get("required") or []) != set(properties or {}):
            return False
    nested = [v for k, v in schema.items() if k not in ("properties", "$defs", "definitions")]
    for group in ("properties", "$defs", "definitions"):
        nested.extend((schema.get(group) or {}).values())
    return all(strict_compatible(item) for item in nested)
