from __future__ import annotations

import html
import re
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import unquote, urlencode, urlsplit

import orjson
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import Timeout

from pawgrab.config import settings
from pawgrab.engine.converter import html_to_text
from pawgrab.engine.public_api import pace
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.url_safety import REDIRECT_STATUS, get_public

_TIMEOUT = 20
_MAX_BYTES = 20 * 1024 * 1024
_MAX_MARKUP = 200_000


async def _download(url: str, host: str) -> tuple[int, bytes]:
    """Status and body of a response, given up on when it grows past the size cap."""
    body = bytearray()
    async with AsyncSession(timeout=_TIMEOUT) as session:
        resp = await get_public(session, url, headers={"User-Agent": settings.api_user_agent, "Accept": "application/json, */*;q=0.5"}, stream=True)
        try:
            async for chunk in resp.aiter_content():
                body += chunk
                if len(body) > _MAX_BYTES:
                    raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"{host} sent more than {_MAX_BYTES // 1024 // 1024} MB")
        finally:
            await resp.aclose()
    return resp.status_code, bytes(body)


async def api_get(url: str, params: dict | None = None, *, missing: str = "Page", readable: tuple[int, ...] = ()) -> bytes:
    """GET a public API as an identified client, with a size cap and the SSRF guard on every hop.
    @param missing str - what to call the thing when the service answers that it does not exist
    @param readable tuple - error statuses whose body is returned for the caller to read
    """
    if params:
        url = f"{url}?{urlencode(params)}"
    host = urlsplit(url).hostname or ""
    await pace(host)
    try:
        status, body = await _download(url, host)
    except Timeout as exc:
        raise PawgrabError(504, ErrorCode.TIMEOUT, f"{host} did not answer within {_TIMEOUT} seconds") from exc
    if status in readable:
        return body
    if status in (404, 410):
        raise PawgrabError.not_found(url, missing)
    if status == 429:
        raise PawgrabError(429, ErrorCode.RATE_LIMITED, f"{host} is rate limiting this server")
    if status >= 400 or status in REDIRECT_STATUS:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"{host} returned HTTP {status}")
    return body


async def api_json(url: str, params: dict | None = None, *, missing: str = "Page", readable: tuple[int, ...] = ()):
    """Like api_get, parsed as JSON."""
    body = await api_get(url, params, missing=missing, readable=readable)
    try:
        return orjson.loads(body)
    except orjson.JSONDecodeError as exc:
        raise PawgrabError(502, ErrorCode.EXTRACTION_FAILED, f"{urlsplit(url).hostname} did not answer with JSON") from exc


def match_path(pattern: str, *hosts: str) -> Callable[[str], re.Match | None]:
    """A matcher for URLs on the given hosts, or their ``www.`` form, whose decoded path fits a pattern."""
    compiled = re.compile(pattern)

    def match(url: str) -> re.Match | None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
        return compiled.fullmatch(unquote(parts.path).rstrip("/")) if parts.scheme in ("http", "https") and host in hosts else None

    return match


def plain(markup: str | None) -> str | None:
    """Text of an HTML fragment, cut when it is longer than any real post."""
    return (html_to_text(f"<div>{markup[:_MAX_MARKUP]}</div>").strip() or None) if markup else None


def unescape(text: str | None) -> str | None:
    return html.unescape(text) if text else None


def iso_time(seconds: int | None) -> str | None:
    """A Unix time as ISO 8601 in UTC."""
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z") if seconds else None
