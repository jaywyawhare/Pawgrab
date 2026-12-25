from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from contextvars import ContextVar
from urllib.parse import urlsplit

import orjson
import structlog

from pawgrab.engine import access

logger = structlog.get_logger()
_KEY = "pawgrab:activity"
_MAX_HOSTS = 10
_MAX_TAGS = 10
_MAX_PENDING = 200
_MAX_ENTRIES = 2000
_TAG_RE = re.compile(r"^[\w.:/-]{1,50}$")

_notes: ContextVar[dict | None] = ContextVar("pawgrab_activity", default=None)
_local: deque[dict] = deque(maxlen=_MAX_ENTRIES)
_pending: set[asyncio.Task] = set()


def begin() -> dict:
    """Start collecting what the current request does."""
    notes = {"target_hosts": [], "cache_hit": False}
    _notes.set(notes)
    return notes


def note_target(url: str) -> None:
    """Add a URL's host to the current request's entry."""
    notes = _notes.get()
    if notes is None or len(notes["target_hosts"]) >= _MAX_HOSTS:
        return
    host = urlsplit(url).hostname
    if host and host not in notes["target_hosts"]:
        notes["target_hosts"].append(host)


def note_cache_hit() -> None:
    notes = _notes.get()
    if notes is not None:
        notes["cache_hit"] = True


def parse_tags(header: str) -> list[str]:
    """Tags from a comma-separated header, without repeats and malformed ones."""
    tags = [tag.strip() for tag in header[:2000].split(",")]
    return [tag for tag in dict.fromkeys(tags) if _TAG_RE.match(tag)][:_MAX_TAGS]


async def _store(entry: dict) -> None:
    from pawgrab.queue.manager import get_redis

    try:
        redis = await get_redis()
        await redis.lpush(_KEY, orjson.dumps(entry).decode())
        await redis.ltrim(_KEY, 0, _MAX_ENTRIES - 1)
    except Exception as exc:
        logger.debug("activity_store_failed", error=str(exc))
        _local.appendleft(entry)


def record(entry: dict) -> None:
    """Log a finished request in the background."""
    if len(_pending) >= _MAX_PENDING:
        return
    task = asyncio.create_task(_store({"timestamp": round(time.time(), 3), **entry}))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _entries() -> list[dict]:
    """All logged requests, newest first."""
    from pawgrab.queue.manager import get_redis

    loop = asyncio.get_running_loop()
    if unsaved := {task for task in _pending if task.get_loop() is loop}:
        await asyncio.wait(unsaved, timeout=1)
    try:
        redis = await get_redis()
        stored = [orjson.loads(raw) for raw in await redis.lrange(_KEY, 0, -1)]
    except Exception as exc:
        logger.debug("activity_read_failed", error=str(exc))
        stored = []
    return sorted([*_local, *stored], key=lambda e: e["timestamp"], reverse=True)


async def search(
    *,
    key_id: str | None = None,
    endpoint: str | None = None,
    host: str | None = None,
    status: int | None = None,
    errors_only: bool = False,
    tag: str | None = None,
    page: int = 1,
    limit: int = 50,
) -> tuple[list[dict], int]:
    """Logged requests that pass every filter, newest first.

    @return tuple - one page of entries, and how many matched in all
    """
    found = [
        entry
        for entry in await _entries()
        if (key_id is None or entry["key_id"] == key_id)
        and (endpoint is None or entry["endpoint"] == endpoint)
        and (host is None or any(access.in_domains(h, [host]) for h in entry["target_hosts"]))
        and (status is None or entry["status"] == status)
        and (not errors_only or entry["status"] >= 400)
        and (tag is None or tag in entry["tags"])
    ]
    start = (page - 1) * limit
    return found[start : start + limit], len(found)
