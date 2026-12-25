from __future__ import annotations

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from pawgrab.engine.antibot import random_impersonate, stealth_headers
from pawgrab.utils.url_safety import REDIRECT_STATUS, get_public

_TIMEOUT = 15
MAX_BYTES = 20 * 1024 * 1024


async def reader_get(url: str, *, cookies: dict | None = None, headers: dict | None = None):
    """GET through the stealth stack, checking every redirect hop against the SSRF guard."""
    async with AsyncSession(impersonate=random_impersonate(), timeout=_TIMEOUT, curl_options={CurlOpt.MAXFILESIZE_LARGE: MAX_BYTES}) as session:
        resp = await get_public(session, url, headers={**stealth_headers(), **(headers or {})}, cookies=cookies, timeout=_TIMEOUT)
    if resp.status_code in REDIRECT_STATUS and resp.headers.get("location"):
        raise ValueError("too many redirects")
    return resp
