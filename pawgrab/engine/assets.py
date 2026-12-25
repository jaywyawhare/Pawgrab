from __future__ import annotations

import base64
import binascii
from urllib.parse import unquote_to_bytes, urljoin

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from pawgrab.engine.antibot import random_impersonate, stealth_headers
from pawgrab.utils.url_safety import get_public

_TIMEOUT_S = 10


class AssetTooLargeError(ValueError):
    pass


def decode_data_url(url: str, limit: int) -> bytes:
    """Bytes held in a ``data:`` URL."""
    head, _, body = url.partition(",")
    if len(body) > limit * 3:
        raise AssetTooLargeError("data URL is too large")
    raw = unquote_to_bytes(body)
    if head.lower().endswith(";base64"):
        try:
            raw = base64.b64decode(raw + b"=" * (-len(raw) % 4))
        except binascii.Error as exc:
            raise ValueError("invalid data URL") from exc
    if len(raw) > limit:
        raise AssetTooLargeError("data URL is too large")
    return raw


async def fetch_asset(url: str, *, limit: int, accept: str, referer: str = "") -> bytes:
    """Download a file a page refers to, refusing private addresses on every hop and bodies over *limit* bytes."""
    if url.startswith("data:"):
        return decode_data_url(url, limit)
    headers = {k: v for k, v in stealth_headers().items() if not k.startswith(("Sec-", "Upgrade"))} | {"Accept": accept}
    if referer:
        headers["Referer"] = urljoin(referer, "/")
    async with AsyncSession(impersonate=random_impersonate(), curl_options={CurlOpt.MAXFILESIZE_LARGE: limit}) as session:
        resp = await get_public(session, url, headers=headers, timeout=_TIMEOUT_S, stream=True)
        try:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            body = bytearray()
            async for chunk in resp.aiter_content():
                body += chunk
                if len(body) > limit:
                    raise AssetTooLargeError("file is too large")
        finally:
            await resp.aclose()
    return bytes(body)
