from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
from collections import OrderedDict
from itertools import islice
from typing import NamedTuple

import orjson
import structlog

from pawgrab.config import settings
from pawgrab.models.monitor import ChangeType, ContentDiff
from pawgrab.utils.text import word_count

logger = structlog.get_logger()
_MAX_CONTENT_CACHE = 1000
_MAX_TEXT_CHARS = 512 * 1024
_content_cache: OrderedDict[str, dict] = OrderedDict()


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _diff_summary(old: str, new: str, max_lines: int = 20) -> str:
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")
    return "\n".join(islice(diff, max_lines))


def _clip(text: str) -> str:
    """The part of a text kept for diffing, cut at the end of a line."""
    if len(text) <= _MAX_TEXT_CHARS:
        return text
    return text[: text.rfind("\n", 0, _MAX_TEXT_CHARS) + 1 or _MAX_TEXT_CHARS]


def compare_content(url: str, current_text: str) -> ContentDiff:
    """Compare *current_text* with the snapshot this process remembers for *url*."""
    current = {"current_hash": _content_hash(current_text), "current_word_count": word_count(current_text)}
    prev = _content_cache.get(url)
    if prev is None:
        return ContentDiff(change_type=ChangeType.ADDED, **current)
    changed = prev["hash"] != current["current_hash"]
    return ContentDiff(
        change_type=ChangeType.MODIFIED if changed else ChangeType.UNCHANGED,
        previous_hash=prev["hash"],
        previous_word_count=prev["word_count"],
        diff_summary=_diff_summary(_clip(prev["text"]), _clip(current_text)) if changed else None,
        **current,
    )


def _redis_key(kind: str, url: str) -> str:
    return f"pawgrab:{kind}:{hashlib.sha256(url.encode()).hexdigest()[:16]}"


def _remember(url: str, snapshot: dict) -> None:
    _content_cache[url] = snapshot
    _content_cache.move_to_end(url)
    while len(_content_cache) > _MAX_CONTENT_CACHE:
        _content_cache.popitem(last=False)


def _expiry(ttl: int | None) -> int | None:
    """Seconds a snapshot is kept; 0 means it never expires."""
    return (settings.monitor_ttl if ttl is None else ttl) or None


async def store_content(url: str, text: str, *, ttl: int | None = None) -> None:
    """Remember a snapshot for later comparison, in memory and in Redis."""
    snapshot = {"hash": _content_hash(text), "word_count": word_count(text), "text": _clip(text)}
    _remember(url, snapshot)
    try:
        from pawgrab.queue.manager import get_redis

        redis = await get_redis()
        await redis.set(_redis_key("monitor", url), orjson.dumps(snapshot).decode(), ex=_expiry(ttl))
    except Exception as exc:
        logger.debug("monitor_redis_store_failed", url=url, error=str(exc))


async def load_content(url: str) -> dict | None:
    """Load the last stored snapshot into memory, preferring the one in Redis."""
    try:
        from pawgrab.queue.manager import get_redis

        redis = await get_redis()
        if raw := await redis.get(_redis_key("monitor", url)):
            _remember(url, orjson.loads(raw))
    except Exception as exc:
        logger.debug("monitor_redis_load_failed", url=url, error=str(exc))
    return _content_cache.get(url)


async def compare_screenshots(url: str, current_screenshot: bytes, *, ttl: int | None = None) -> dict | None:
    """Store a screenshot and compare it with the previous one. None when Redis is unavailable."""
    key = _redis_key("screenshot", url)
    try:
        from pawgrab.queue.manager import get_redis

        redis = await get_redis()
        previous_b64 = await redis.get(key)
        await redis.set(key, base64.b64encode(current_screenshot).decode(), ex=_expiry(ttl))
    except Exception as exc:
        logger.debug("screenshot_redis_failed", url=url, error=str(exc))
        return None
    if previous_b64 is None:
        return {
            "has_previous": False,
            "changed": False,
            "diff_percentage": 0.0,
            "message": "First screenshot stored, no previous to compare",
        }
    diff_pct = await asyncio.to_thread(_pixel_diff_percentage, base64.b64decode(previous_b64), current_screenshot)
    changed = diff_pct > 1.0
    return {
        "has_previous": True,
        "changed": changed,
        "diff_percentage": round(diff_pct, 2),
        "previous_screenshot_base64": previous_b64,
        "message": f"{'Changes detected' if changed else 'No significant changes'} ({diff_pct:.1f}% pixels differ)",
    }


def _pixel_diff_percentage(img1_bytes: bytes, img2_bytes: bytes) -> float:
    """Percentage of differing pixels, counting the area outside the overlap as changed.
    @return float - 100 when an image cannot be decoded
    """
    if img1_bytes == img2_bytes:
        return 0.0
    first, second = _decode_pixels(img1_bytes), _decode_pixels(img2_bytes)
    if first is None or second is None or first.channels != second.channels:
        return 100.0
    width, height = min(first.width, second.width), min(first.height, second.height)
    overlap = width * height
    total = first.width * first.height + second.width * second.height - overlap
    if not total:
        return 100.0
    changed = _count_differing(_crop(first, width, height), _crop(second, width, height), first.channels)
    return (changed + total - overlap) / total * 100


def _crop(image: _Pixels, width: int, height: int) -> bytes:
    """Samples of the top-left *width* x *height* pixels."""
    stride, row = image.width * image.channels, width * image.channels
    if stride == row:
        return image.samples[: row * height]
    return b"".join(image.samples[start : start + row] for start in range(0, stride * height, stride))


def _count_differing(a: bytes, b: bytes, channels: int) -> int:
    """Number of differing pixels, found by XOR on whole integers."""
    changed = 0
    chunk = channels * 65536
    for start in range(0, len(a), chunk):
        one, two = a[start : start + chunk], b[start : start + chunk]
        if one == two:
            continue
        delta = (int.from_bytes(one) ^ int.from_bytes(two)).to_bytes(len(one))
        merged = 0
        for channel in range(channels):
            merged |= int.from_bytes(delta[channel::channels])
        pixels = len(one) // channels
        changed += pixels - merged.to_bytes(pixels).count(0)
    return changed


class _Pixels(NamedTuple):
    width: int
    height: int
    channels: int
    samples: bytes


def _decode_pixels(img_bytes: bytes) -> _Pixels | None:
    try:
        import fitz

        pix = fitz.Pixmap(img_bytes)
        return _Pixels(pix.width, pix.height, pix.n, pix.samples)
    except Exception:
        return None
