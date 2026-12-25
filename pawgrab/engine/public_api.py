from __future__ import annotations

import asyncio
import math
import re
import time
from urllib.parse import urlencode, urlsplit

from curl_cffi.requests import AsyncSession

from pawgrab.utils.text import tokenize
from pawgrab.utils.url_safety import get_public

_TIMEOUT = 15
_MAX_WAIT = 8.0
_GAPS = {"export.arxiv.org": 3.0, "api.gdeltproject.org": 5.0, "nominatim.openstreetmap.org": 1.1, "crates.io": 1.0}
_next_slot: dict[str, float] = {}
_STOPWORDS = frozenset(
    "a an and are as at be been but by can could did do does for from had has have how i if in into is it its me my of on or our should "
    "than that the their then there these this those to was we were what when where which who whom why will with would you your".split()
)
_DATE_RE = re.compile(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?")


async def pace(host: str, max_wait: float = math.inf) -> None:
    """Wait for the host's next free slot, or raise when it is more than *max_wait* seconds away."""
    gap = _GAPS.get(host)
    if not gap:
        return
    now = time.monotonic()
    start = max(now, _next_slot.get(host, 0.0))
    if start - now > max_wait:
        raise RuntimeError(f"{host} is rate limited")
    _next_slot[host] = start + gap
    await asyncio.sleep(start - now)


async def api_get(url: str, params: dict | None = None, headers: dict | None = None):
    """GET a public API of the server's choosing, spacing out requests where its terms ask for it. Raises on any status but 200."""
    host = urlsplit(url).hostname or ""
    await pace(host, _MAX_WAIT)
    query = urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
    async with AsyncSession(timeout=_TIMEOUT) as session:
        resp = await get_public(session, f"{url}?{query}" if query else url, headers={"User-Agent": "Pawgrab/1.0", **(headers or {})}, timeout=_TIMEOUT, target=False)
    if resp.status_code != 200:
        raise RuntimeError(f"{host} answered HTTP {resp.status_code}")
    return resp


def keywords(query: str, limit: int = 8) -> list[str]:
    """The query's words without filler, for APIs that require every word to match."""
    words = list(dict.fromkeys(re.findall(r"[\w.+#-]*\w[+#]*", query)))
    kept = [w for w in words if w.lower() not in _STOPWORDS and tokenize(w)]
    return (kept or words)[:limit]


def snippet(text: str, limit: int = 500) -> str:
    """Text on one line, cut at a word when it is too long."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: text.rfind(" ", 0, limit)] + "..."


def iso_date(value: object) -> str | None:
    """Normalise a year-month-day date, padding single digits."""
    m = _DATE_RE.match(str(value or ""))
    if not m:
        return None
    return f"{m[1]}-{int(m[2]):02d}" + (f"-{int(m[3]):02d}" if m[3] else "")
