from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import Counter
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import structlog
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.engine.ranking import bm25_from_counts
from pawgrab.utils.text import term_pattern, tokenize

logger = structlog.get_logger()

_UNREACHABLE = (RedisConnectionError, RedisTimeoutError, OSError)
_PREFIX = "pawgrab:index:"
_KEYSET = f"{_PREFIX}__keys__"

_READ_BATCH = 50
_SUMMARY_BATCH = 500
_EVICT_SAMPLE = 20
_LOCAL_MAX = 500

_local: dict[str, dict] = {}


def _key(url: str) -> str:
    return _PREFIX + hashlib.sha256(url.encode()).hexdigest()[:24]


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


async def _redis():
    try:
        from pawgrab.queue.manager import get_redis

        return await get_redis()
    except Exception:
        return None


async def upsert(url: str, markdown: str, title: str = "", description: str = "", *, final_url: str = "") -> bool:
    """Index or refresh a page.
    @return bool - whether new content was written
    """
    if not settings.index_enabled or not markdown or not markdown.strip():
        return False
    if "@" in urlsplit(url).netloc:
        return False
    content_hash = hashlib.sha256(markdown.encode()).hexdigest()[:16]
    entry = {
        "url": url,
        "title": (title or "")[:300],
        "description": (description or "")[:500],
        "markdown": markdown[:200_000],
        "markdown_hash": content_hash,
        "word_count": len(markdown.split()),
        "fetched_at": int(time.time()),
        "domain": _domain(url),
        "final_url": final_url or url,
    }
    key = _key(url)
    redis = await _redis()
    if redis is None:
        return _local_upsert(key, entry)
    try:
        unchanged = await redis.hget(key, "markdown_hash") == content_hash
        fields = {"fetched_at": entry["fetched_at"]} if unchanged else entry
        await redis.hset(key, mapping={k: str(v) for k, v in fields.items()})
        if settings.index_ttl:
            await redis.expire(key, settings.index_ttl)
        if not unchanged:
            await redis.sadd(_KEYSET, key)
            await _evict(redis)
        return not unchanged
    except _UNREACHABLE as exc:
        logger.debug("index_redis_unreachable", error=str(exc))
        return _local_upsert(key, entry)
    except Exception as exc:
        logger.warning("index_upsert_failed", url=url, error=str(exc))
        return False


def _local_upsert(key: str, entry: dict) -> bool:
    prev = _local.get(key)
    if prev and prev.get("markdown_hash") == entry["markdown_hash"]:
        prev["fetched_at"] = entry["fetched_at"]
        return False
    while len(_local) >= min(settings.index_max_entries, _LOCAL_MAX) and key not in _local:
        _local.pop(next(iter(_local)))
    _local[key] = entry
    return True


async def _evict(redis) -> None:
    """Hold the index at its cap by dropping expired pointers, else the oldest of a random sample."""
    excess = int(await redis.scard(_KEYSET)) - settings.index_max_entries
    if excess <= 0:
        return
    sample = await redis.srandmember(_KEYSET, _EVICT_SAMPLE)
    ages = [(int(await redis.hget(key, "fetched_at") or 0), key) for key in sample]
    stale = [key for age, key in sorted(ages) if not age]
    drop = stale or [key for _, key in sorted(ages)[: min(excess, _EVICT_SAMPLE // 2)]]
    await redis.delete(*drop)
    await redis.srem(_KEYSET, *drop)


async def _scan(*fields: str) -> AsyncIterator[list[dict]]:
    """Yield *fields* of every entry, a batch at a time."""
    redis = await _redis()
    if redis is None:
        yield list(_local.values())
        return
    try:
        keys = list(await redis.smembers(_KEYSET))
        for start in range(0, len(keys), _READ_BATCH):
            batch = keys[start : start + _READ_BATCH]
            pipe = redis.pipeline(transaction=False)
            for key in batch:
                pipe.hmget(key, *fields)
            rows = await pipe.execute()
            expired = [key for key, row in zip(batch, rows, strict=True) if row[0] is None]
            if expired:
                await redis.srem(_KEYSET, *expired)
            yield [dict(zip(fields, row, strict=True)) for row in rows if row[0] is not None]
    except _UNREACHABLE:
        yield list(_local.values())
    except Exception as exc:
        logger.warning("index_scan_failed", error=str(exc))


def _term_counts(pattern: re.Pattern[str], pages: list[str]) -> list[Counter[str]]:
    return [Counter(pattern.findall(page.lower())) for page in pages]


async def search(query: str, k: int = 10, include_content: bool = False) -> list[dict]:
    """Return up to *k* entries ranked by lexical relevance to the query."""
    terms = set(tokenize(query))
    if not terms:
        return []
    urls: list[str] = []
    counts: list[Counter[str]] = []
    pattern = term_pattern(terms)
    lengths: list[int] = []
    async for batch in _scan("url", "markdown", "final_url"):
        batch = [entry for entry in batch if _readable(entry)]
        pages = [entry["markdown"] or "" for entry in batch]
        urls += [entry["url"] for entry in batch]
        lengths += map(len, pages)
        counts += await asyncio.to_thread(_term_counts, pattern, pages)
    scores = bm25_from_counts(terms, counts, lengths)
    hits: list[dict] = []
    for url, score in sorted(zip(urls, scores, strict=True), key=lambda pair: pair[1], reverse=True)[:k]:
        entry = await get(url) if score > 0 else None
        if entry is None:
            continue
        hit = {
            "url": entry.get("url", ""),
            "title": entry.get("title", ""),
            "word_count": int(entry.get("word_count", 0) or 0),
            "fetched_at": int(entry.get("fetched_at", 0) or 0),
            "markdown_hash": entry.get("markdown_hash", ""),
            "score": round(float(score), 4),
        }
        if include_content:
            hit["markdown"] = entry.get("markdown", "")
        hits.append(hit)
    return hits


def _readable(entry: dict) -> bool:
    """Whether the caller's key may read a page, both where it was asked for and where it ended up."""
    return access.allows(entry.get("url") or "") and access.allows(entry.get("final_url") or entry.get("url") or "")


async def get(url: str) -> dict | None:
    key = _key(url)
    redis = await _redis()
    try:
        entry = await redis.hgetall(key) if redis is not None else _local.get(key)
    except _UNREACHABLE:
        entry = _local.get(key)
    except Exception:
        return None
    return entry if entry and _readable(entry) else None


async def summaries(urls: list[str]) -> dict[str, dict[str, str]]:
    """Titles and descriptions of the given pages, for those that are indexed."""
    if not settings.index_enabled:
        return {}
    fields = ("title", "description")
    found: dict[str, dict[str, str]] = {}
    redis = await _redis()
    try:
        for start in range(0, len(urls) if redis is not None else 0, _SUMMARY_BATCH):
            batch = urls[start : start + _SUMMARY_BATCH]
            pipe = redis.pipeline(transaction=False)
            for url in batch:
                pipe.hmget(_key(url), *fields, "url", "final_url")
            rows = await pipe.execute()
            for url, (title, description, *address) in zip(batch, rows, strict=True):
                if (title or description) and _readable(dict(zip(("url", "final_url"), address, strict=True))):
                    found[url] = {"title": title, "description": description}
    except Exception as exc:
        logger.debug("index_summaries_failed", error=str(exc))
    for url in urls if _local else ():
        if (entry := _local.get(_key(url))) and _readable(entry):
            found.setdefault(url, {field: entry.get(field, "") for field in fields})
    return found


async def stats() -> dict:
    redis = await _redis()
    in_memory = {"enabled": settings.index_enabled, "entries": len(_local), "store": "memory"}
    if redis is None:
        return in_memory
    try:
        count = await redis.scard(_KEYSET)
    except _UNREACHABLE:
        return in_memory
    except Exception:
        count = 0
    return {"enabled": settings.index_enabled, "entries": int(count or 0), "store": "redis"}


async def delete_domain(domain: str) -> int:
    """Drop every indexed entry for a domain.
    @return int - entries removed
    """
    domain = domain.lower().removeprefix("www.")
    entries = [entry async for batch in _scan("url", "domain") for entry in batch]
    removed = 0
    redis = await _redis()
    for entry in entries:
        if entry.get("domain") == domain or _domain(entry.get("url", "")) == domain:
            key = _key(entry.get("url", ""))
            gone = _local.pop(key, None) is not None
            if redis is not None:
                try:
                    await redis.delete(key)
                    await redis.srem(_KEYSET, key)
                    gone = True
                except Exception as exc:
                    logger.debug("index_delete_failed", error=str(exc))
            removed += gone
    return removed
