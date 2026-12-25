from __future__ import annotations

import time
from collections.abc import AsyncIterator

import orjson
from arq.constants import retry_key_prefix

from pawgrab.config import settings
from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import JobError
from pawgrab.models.crawl import ActiveCrawl
from pawgrab.queue import manager
from pawgrab.utils.url_safety import SSRFError

MAX_ERRORS = 10_000
_DOWNLOAD_BATCH = 10
_RETRY_KEY_TTL_S = 88_400


def error_entry(url: str, error: str | Exception, status_code: int | None = None) -> dict:
    """An error-list entry for a page that could not be scraped."""
    message = str(error) or type(error).__name__
    if isinstance(error, (SSRFError, ValueError)):
        code = ErrorCode.VALIDATION_ERROR
    elif isinstance(error, PermissionError):
        code = ErrorCode.ROBOTS_BLOCKED
    elif isinstance(error, TimeoutError):
        code = ErrorCode.TIMEOUT
    elif status_code == 429:
        code = ErrorCode.RATE_LIMITED
    else:
        code = ErrorCode.FETCH_FAILED
    return {"url": url[:2000], "error": message[:500], "code": code.value, "status_code": status_code or None, "at": int(time.time())}


async def append_errors(prefix: str, job_id: str, *errors: dict) -> None:
    """Add entries to a job's error list, keeping the first MAX_ERRORS."""
    redis = await manager.get_redis()
    key = manager._errors_key(prefix, job_id)
    async with redis.pipeline() as pipe:
        for error in errors[:MAX_ERRORS]:
            pipe.rpush(key, orjson.dumps(error).decode())
        pipe.ltrim(key, 0, MAX_ERRORS - 1)
        pipe.expire(key, settings.job_ttl_seconds)
        await pipe.execute()


async def list_errors(prefix: str, job_id: str, *, page: int, limit: int) -> tuple[list[JobError], int]:
    """One page of a job's errors.

    @return tuple - (errors, total number stored)
    """
    redis = await manager.get_redis()
    key = manager._errors_key(prefix, job_id)
    start = (page - 1) * limit
    raw = await redis.lrange(key, start, start + limit - 1)
    return [JobError(**orjson.loads(entry)) for entry in raw], await redis.llen(key)


async def iter_results(prefix: str, job_id: str) -> AsyncIterator[str]:
    """Yield the results stored so far as JSON lines, a few at a time."""
    redis = await manager.get_redis()
    key = manager._results_key(prefix, job_id)
    total = await redis.llen(key)
    for start in range(0, total, _DOWNLOAD_BATCH):
        rows = await redis.lrange(key, start, min(start + _DOWNLOAD_BATCH, total) - 1)
        if rows:
            yield "\n".join(rows) + "\n"


async def mark_started(prefix: str, job_id: str) -> tuple[float, bool]:
    """Record when a job first ran.

    @return tuple - (that Unix time, whether it is now)
    """
    redis = await manager.get_redis()
    key = manager._key(prefix, job_id)
    started = float(await redis.hget(key, "started_at") or 0)
    if started:
        return started, False
    now = time.time()
    await redis.hset(key, mapping={"started_at": now})
    return now, True


async def renew_tries(ctx: dict, prefix: str, job_id: str) -> bool:
    """Let a job that made progress run again without using up its tries.

    @return bool - False outside a queue worker
    """
    redis, run_id = ctx.get("redis"), ctx.get("job_id")
    if redis is None or run_id is None:
        return False
    await redis.set(retry_key_prefix + run_id, 1, ex=_RETRY_KEY_TTL_S)
    await manager.update_job(prefix, job_id, run_try=1)
    return True


async def load_done(prefix: str, job_id: str) -> set[int]:
    """Positions of the batch URLs whose results are stored."""
    redis = await manager.get_redis()
    return {int(position) for position in await redis.smembers(manager._done_key(prefix, job_id))}


async def get_field(prefix: str, job_id: str, field: str) -> str | None:
    redis = await manager.get_redis()
    return await redis.hget(manager._key(prefix, job_id), field) or None


async def active_crawls(limit: int) -> tuple[list[ActiveCrawl], int]:
    """The caller's queued and running crawls, newest first.

    @return tuple - (crawls, total number)
    """
    redis = await manager.get_redis()
    crawls = []
    for member in await redis.smembers(manager._ACTIVE_KEY):
        prefix, job_id = member.split(":")
        data = await manager.read_job(prefix, job_id) if prefix == "crawl" else {}
        if data.get("url") and data.get("status") not in manager.TERMINAL:
            crawls.append(ActiveCrawl(**{name: data[name] for name in ActiveCrawl.model_fields if name in data}))
    crawls.sort(key=lambda crawl: crawl.created_at, reverse=True)
    return crawls[:limit], len(crawls)
