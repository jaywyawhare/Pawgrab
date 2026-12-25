from __future__ import annotations

import asyncio
import time

import structlog
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from protego import Protego

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.utils.url import get_base_url
from pawgrab.utils.url_safety import get_public

logger = structlog.get_logger()
_USER_AGENT = "Pawgrab"
_FAILURE_TTL = 300
_MAX_CACHE_SIZE = 2000
_cache: dict[str, tuple[Protego | None, float, bool]] = {}
_cache_lock = asyncio.Lock()
_inflight: dict[str, asyncio.Task[Protego | None]] = {}
_MAX_ROBOTS_BYTES = 5 * 1024 * 1024
_MAX_PARSED_CHARS = 500 * 1024


async def is_allowed(url: str) -> bool:
    """Whether robots.txt lets us fetch a URL; always true when the check is disabled."""
    if not settings.respect_robots:
        return True
    parser = await _rules_for(url)
    return parser is None or parser.can_fetch(url, _USER_AGENT)


async def _rules_for(url: str) -> Protego | None:
    """The site's parsed robots.txt, cached; one fetch is shared by all callers and outlives any that time out."""
    base = get_base_url(url)
    async with _cache_lock:
        if base in _cache:
            parser, cached_at, was_failure = _cache[base]
            ttl = _FAILURE_TTL if was_failure else settings.robots_cache_ttl
            if time.monotonic() - cached_at < ttl:
                return parser
        task = _inflight.get(base)
        if task is None:
            task = _inflight[base] = asyncio.create_task(_fetch_and_cache(base))
    return await asyncio.shield(task)


async def _fetch_and_cache(base: str) -> Protego | None:
    try:
        parser = await _fetch_robots(base)
        async with _cache_lock:
            if len(_cache) >= _MAX_CACHE_SIZE:
                oldest = min(_cache, key=lambda k: _cache[k][1])
                del _cache[oldest]
            _cache[base] = (parser, time.monotonic(), parser is None)
        return parser
    finally:
        _inflight.pop(base, None)


_DENY_ALL = "User-agent: *\nDisallow: /"


def _parse(text: str) -> Protego:
    """Parse whole lines up to the size that RFC 9309 asks crawlers to read."""
    return Protego.parse(text if len(text) <= _MAX_PARSED_CHARS else text[:_MAX_PARSED_CHARS].rpartition("\n")[0])


async def _fetch_robots(base_url: str) -> Protego | None:
    robots_url = f"{base_url}/robots.txt"
    try:
        async with AsyncSession(impersonate="safari184", curl_options={CurlOpt.MAXFILESIZE_LARGE: _MAX_ROBOTS_BYTES}) as session:
            with access.acting_as(None):
                resp = await get_public(session, robots_url, timeout=settings.robots_fetch_timeout)
        if resp.status_code == 200:
            return await asyncio.to_thread(_parse, resp.text)
        if resp.status_code < 500:
            return None
    except Exception:
        logger.info("robots_fetch_failed", url=robots_url)
    return Protego.parse(_DENY_ALL) if settings.robots_fail_closed else None


async def crawl_hints(url: str) -> tuple[float | None, list[str]]:
    """Crawl-delay and sitemap URLs from the site's robots.txt."""
    parser = await _rules_for(url)
    if parser is None:
        return None, []
    delay = parser.crawl_delay(_USER_AGENT)
    return (float(delay) if delay else None), list(parser.sitemaps)


def clear_cache():
    _cache.clear()
