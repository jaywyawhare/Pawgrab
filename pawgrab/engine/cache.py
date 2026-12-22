from __future__ import annotations

import hashlib
from urllib.parse import urlsplit

import orjson
import structlog

from pawgrab.queue import manager

logger = structlog.get_logger()
_DEFAULT_TTL = 300
_SHAREABLE_HEADERS = frozenset({"accept", "accept-language", "referer", "user-agent"})


def is_shareable(
    *,
    url: str = "",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    session_id: str | None = None,
    actions: list | None = None,
    monitor: bool = False,
    hooks: object | None = None,
) -> bool:
    """Whether a response may be kept for, or served to, anyone but its caller."""
    if cookies or session_id or actions or monitor or hooks:
        return False
    if "@" in urlsplit(url).netloc:
        return False
    return all(name.lower() in _SHAREABLE_HEADERS for name in headers or {})


def _cache_key(url: str, params: dict) -> str:
    """Generate a deterministic cache key from URL and request params."""
    raw = orjson.dumps(
        {"url": url, **{k: v for k, v in params.items() if v is not None}},
        option=orjson.OPT_SORT_KEYS | orjson.OPT_NON_STR_KEYS,
    )
    return f"pawgrab:cache:{hashlib.sha256(raw).hexdigest()}"


async def get_cached(url: str, params: dict) -> dict | None:
    """Return cached response dict or None."""
    try:
        redis = await manager.get_redis()
        raw = await redis.get(_cache_key(url, params))
        if raw:
            logger.debug("cache_hit", url=url)
            return orjson.loads(raw)
    except Exception as exc:
        logger.debug("cache_get_failed", error=str(exc))
    return None


async def set_cached(url: str, params: dict, response_dict: dict, ttl: int = _DEFAULT_TTL) -> None:
    """Cache a response dict with TTL."""
    if ttl <= 0:
        return
    try:
        redis = await manager.get_redis()
        key = _cache_key(url, params)
        await redis.set(key, orjson.dumps(response_dict).decode(), ex=ttl)
        logger.debug("cache_set", url=url, ttl=ttl)
    except Exception as exc:
        logger.debug("cache_set_failed", error=str(exc))
