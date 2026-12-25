from __future__ import annotations

import asyncio
import base64
import re

import orjson
import structlog

from pawgrab.engine import access
from pawgrab.engine.browser import assert_public_server
from pawgrab.utils.url_safety import SSRFError, assert_public_url, is_credential_header

logger = structlog.get_logger()
_MAX_RESPONSES = 100
_MAX_BODY_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_BYTES = 10 * 1024 * 1024
_MAX_READ_BYTES = 20 * 1024 * 1024
_MAX_READS = 4
_TEXT_TYPES = ("text/", "application/javascript", "application/x-javascript", "application/x-www-form-urlencoded", "application/x-ndjson", "application/graphql")
_CHARSET_RE = re.compile(r"utf-?8|utf-?16([lb]e)?|(us-)?ascii|latin-?1|iso-?8859-\d{1,2}|windows-\d{3,4}|cp\d{3,4}|shift[-_]jis|euc-(jp|kr)|gb(k|2312|18030)|big5|koi8-[ru]")
REDACTED = "[redacted]"


def redact_headers(headers) -> dict[str, str]:
    """Headers with the values that carry credentials blanked."""
    return {k: REDACTED if is_credential_header(k) else v for k, v in dict(headers).items()}


def url_matches(pattern: str, url: str) -> bool:
    """Whether a full URL matches a pattern in which only ``*`` is special."""
    head, *rest = pattern.split("*")
    if not rest:
        return url == pattern
    *middle, tail = rest
    if not url.startswith(head):
        return False
    pos = len(head)
    for part in middle:
        found = url.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return url.endswith(tail) and len(url) - len(tail) >= pos


def _is_json(mime: str) -> bool:
    return mime.endswith(("/json", "+json")) or mime == "text/json"


def decode_body(body: bytes, content_type: str, limit: int) -> dict:
    """Body fields of a captured response, at most *limit* bytes of it.
    @return dict - body, encoding (json, text or base64), size and truncated
    """
    mime, _, params = content_type.lower().partition(";")
    mime = mime.strip()
    fields = {"body": None, "encoding": None, "size": len(body), "truncated": len(body) > limit}
    if _is_json(mime) and not fields["truncated"]:
        try:
            decoded = orjson.loads(body)
            orjson.dumps([[[[decoded]]]])
            return {**fields, "body": decoded, "encoding": "json"}
        except (orjson.JSONDecodeError, TypeError):
            pass
    if _is_json(mime) or mime.startswith(_TEXT_TYPES) or mime.endswith(("xml", "html")) or (not mime and b"\0" not in body[:2048]):
        charset = params.partition("charset=")[2].split(";")[0].strip(" \"'")
        try:
            text = body[:limit].decode(charset if _CHARSET_RE.fullmatch(charset) else "utf-8", errors="replace")
        except LookupError:
            text = body[:limit].decode("utf-8", errors="replace")
        return {**fields, "body": text, "encoding": "text"}
    if not fields["truncated"]:
        fields |= {"body": base64.b64encode(body).decode(), "encoding": "base64"}
    return fields


class ResponseRecorder:
    def __init__(self, patterns: list[str], *, proxied: bool = False):
        """Record the responses whose URL matches a pattern.
        @param proxied bool - the peer is a proxy, so its address says nothing
        """
        self._patterns = patterns
        self._proxied = proxied
        self._key = access.current()
        self._entries: list[dict] = []
        self._unchecked: list[dict] = []
        self._unfinished: list[dict] = []
        self._tasks: list[asyncio.Future] = []
        self._reads = asyncio.Semaphore(_MAX_READS)
        self._left = _MAX_TOTAL_BYTES

    def on_response(self, response) -> None:
        """Handler for the page's ``response`` event."""
        url = response.url
        if len(self._entries) >= _MAX_RESPONSES or not any(url_matches(p, url) for p in self._patterns):
            return
        headers = dict(response.headers)
        entry = {
            "url": url,
            "method": response.request.method,
            "resource_type": response.request.resource_type,
            "status": response.status,
            "headers": redact_headers(headers),
            "content_type": headers.get("content-type"),
            "body": None,
            "encoding": None,
            "size": None,
            "truncated": False,
        }
        self._entries.append(entry)
        self._unchecked.append(entry)
        self._unfinished.append(entry)
        self._tasks.append(asyncio.ensure_future(self._read(response, entry)))

    async def _read(self, response, entry: dict) -> None:
        await self._fill(response, entry)
        self._unfinished = [e for e in self._unfinished if e is not entry]

    async def _fill(self, response, entry: dict) -> None:
        try:
            with access.acting_as(self._key):
                await assert_public_url(entry["url"])
            if not self._proxied:
                await assert_public_server(response, entry["url"])
        except SSRFError:
            self._entries = [e for e in self._entries if e is not entry]
            return
        self._unchecked = [e for e in self._unchecked if e is not entry]
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > _MAX_READ_BYTES:
            entry |= {"size": int(declared), "truncated": True}
            return
        if 300 <= entry["status"] < 400:
            return
        await response.finished()
        async with self._reads:
            try:
                body = await response.body()
            except Exception as exc:
                logger.debug("response_body_unavailable", error=type(exc).__name__)
                entry["error"] = "The body was not available"
                return
            if entry["resource_type"] == "document" and "application/pdf" in (entry["content_type"] or "").lower() and b"%PDF-" not in body[:1024]:
                entry["error"] = "The body was not available: the browser opened the PDF in its viewer"
                return
            entry |= decode_body(body, entry["content_type"] or "", min(_MAX_BODY_BYTES, max(self._left, 0)))
            if entry["body"] is not None:
                self._left -= min(len(body), _MAX_BODY_BYTES)

    async def finish(self, seconds: float) -> list[dict]:
        """The recorded responses in arrival order, after a last wait for bodies still loading. Those whose address was not checked in time are left out."""
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=seconds)
        for entry in self._unfinished:
            entry["error"] = "The body did not finish loading"
        self.close()
        return [e for e in self._entries if not any(e is u for u in self._unchecked)]

    def close(self) -> None:
        """Stop reading bodies."""
        for task in self._tasks:
            task.cancel()
