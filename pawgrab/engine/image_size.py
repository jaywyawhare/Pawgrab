from __future__ import annotations

import asyncio
import re
import struct

import structlog
from curl_cffi.requests import AsyncSession

from pawgrab.engine.antibot import random_impersonate
from pawgrab.engine.browser import close_quietly
from pawgrab.models.page_outputs import PageImage
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.url_safety import get_public

logger = structlog.get_logger()
MAX_PROBES = 40
_CONCURRENCY = 6
_HEAD_BYTES = 128 * 1024
_IMAGE_TIMEOUT_S = 6
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_SVG_LENGTH = re.compile(rb"""\s(width|height)\s*=\s*["']\s*(\d{1,6}(?:\.\d{1,6})?)\s*(?:px)?\s*["']""")
_SVG_VIEWBOX = re.compile(rb"""\sviewBox\s*=\s*["']\s*[-\d.]{1,20}[\s,]{1,4}[-\d.]{1,20}[\s,]{1,4}(\d{1,6}(?:\.\d{1,6})?)[\s,]{1,4}(\d{1,6}(?:\.\d{1,6})?)""")


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from the frame header of a JPEG."""
    at = 2
    while at + 9 <= len(data):
        if data[at] != 0xFF:
            return None
        marker = data[at + 1]
        if marker in _JPEG_FRAMES:
            height, width = struct.unpack_from(">HH", data, at + 5)
            return width, height
        at += 1 if marker == 0xFF else 2 if 0xD0 <= marker <= 0xD8 or marker == 0x01 else 2 + max(2, struct.unpack_from(">H", data, at + 2)[0])
    return None


def webp_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from the first chunk of a WebP file."""
    match data[12:16]:
        case b"VP8X":
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        case b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        case b"VP8 ":
            width, height = struct.unpack_from("<HH", data, 26)
            return width & 0x3FFF, height & 0x3FFF
    return None


def _svg_size(data: bytes) -> tuple[int, int] | None:
    start = data.find(b"<svg")
    end = data.find(b">", start)
    if start < 0 or end < 0:
        return None
    tag = data[start:end]
    lengths = dict(_SVG_LENGTH.findall(tag))
    if len(lengths) == 2:
        return round(float(lengths[b"width"])), round(float(lengths[b"height"]))
    box = _SVG_VIEWBOX.search(tag)
    return (round(float(box[1])), round(float(box[2]))) if box else None


def image_size(data: bytes) -> tuple[int, int] | None:
    """Pixel width and height from the first bytes of an image file, or None."""
    size = None
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            size = struct.unpack_from(">II", data, 16)
        elif data.startswith((b"GIF87a", b"GIF89a")):
            size = struct.unpack_from("<HH", data, 6)
        elif data.startswith(b"\xff\xd8"):
            size = jpeg_size(data)
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            size = webp_size(data)
        elif data[4:8] == b"ftyp" and (at := data.find(b"ispe")) > 0:
            size = struct.unpack_from(">II", data, at + 8)
        elif b"<svg" in data[:4096]:
            size = _svg_size(data)
    except struct.error:
        return None
    return size if size and all(size) else None


async def _read_head(session: AsyncSession, url: str) -> bytes:
    """First bytes of a file; the transfer stops once the header fits."""
    resp = await get_public(session, url, timeout=_IMAGE_TIMEOUT_S, stream=True, headers={"Accept": "image/*,*/*;q=0.8"})
    try:
        if resp.status_code not in (200, 206):
            return b""
        data = b""
        async for chunk in resp.aiter_content():
            data += chunk
            if len(data) >= _HEAD_BYTES or image_size(data):
                break
        return data[:_HEAD_BYTES]
    finally:
        await resp.aclose()


async def probe_dimensions(images: list[PageImage], budget_s: float) -> int:
    """Fill in the size of images that do not declare one.
    @param budget_s float - seconds for all of them together
    @return int - images left without a size
    """
    missing = [image for image in images if image.dimensions is None]
    slots = asyncio.Semaphore(_CONCURRENCY)

    async def probe(session: AsyncSession, image: PageImage) -> None:
        async with slots:
            try:
                await guard_url(image.url)
                size = image_size(await _read_head(session, image.url))
            except Exception as exc:
                logger.debug("image_probe_failed", url=image.url, error=str(exc))
                return
        if size:
            image.width, image.height = size
            image.dimensions = "probed"

    if missing and budget_s > 0:
        session = AsyncSession(impersonate=random_impersonate())
        tasks = [asyncio.ensure_future(probe(session, image)) for image in missing[:MAX_PROBES]]
        try:
            await asyncio.wait(tasks, timeout=budget_s)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await close_quietly(session)
    return sum(image.dimensions is None for image in missing)
