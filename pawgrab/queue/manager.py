from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import orjson
import structlog
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from pawgrab.config import settings
from pawgrab.models.batch import BatchJobStatus
from pawgrab.models.batch_extract import BatchExtractJobStatus
from pawgrab.models.common import PaginatedJobResult
from pawgrab.models.crawl import CrawlJobStatus, CrawlStatus
from pawgrab.queue.pool import JOB_ID_RE, close_arq_pool

logger = structlog.get_logger()
_redis: Redis | None = None
_redis_lock = asyncio.Lock()
_HEARTBEAT_INTERVAL = 15
_REDIS_DOWN_COOLDOWN_S = 5.0
_JOBS_INDEX_KEEP_S = 7 * 86400
MAX_TRIES = 5
HEARTBEAT_S = 10.0
_ALIVE_TTL_S = 60
_ACTIVE_KEY = "pawgrab:active_jobs"
DEAD_ERROR = "The worker stopped before the job finished"
TERMINAL = (CrawlStatus.COMPLETED, CrawlStatus.FAILED, CrawlStatus.CANCELLED)


class _FailFastRedis(Redis):
    _down_until = 0.0

    async def execute_command(self, *args, **options):
        if time.monotonic() < self._down_until:
            raise RedisConnectionError("Redis is unavailable (recent connection failure)")
        try:
            return await super().execute_command(*args, **options)
        except (RedisConnectionError, RedisTimeoutError):
            self._down_until = time.monotonic() + _REDIS_DOWN_COOLDOWN_S
            raise


async def get_redis() -> Redis:
    global _redis
    if _redis is None:
        async with _redis_lock:
            if _redis is None:
                _redis = _FailFastRedis.from_url(
                    settings.redis_url,
                    retry=Retry(NoBackoff(), 0),
                    decode_responses=True,
                    socket_timeout=settings.redis_operation_timeout,
                    socket_connect_timeout=settings.redis_operation_timeout,
                )
    return _redis


async def close_redis():
    global _redis
    if _redis:
        await _redis.aclose()
        _redis = None
    await close_arq_pool()


def _key(prefix: str, job_id: str) -> str:
    return f"pawgrab:{prefix}:{job_id}"


def _results_key(prefix: str, job_id: str) -> str:
    return f"{_key(prefix, job_id)}:results"


def _jobs_index(prefix: str) -> str:
    return f"pawgrab:{prefix}:index"


def _alive_key(prefix: str, job_id: str) -> str:
    return f"{_key(prefix, job_id)}:alive"


async def beat(prefix: str, job_id: str) -> None:
    """Refresh the job's heartbeat, which expires soon after its worker dies."""
    redis = await get_redis()
    await redis.set(_alive_key(prefix, job_id), "1", ex=_ALIVE_TTL_S)


async def begin_run(prefix: str, job_id: str, run_id: str, job_try: int) -> bool:
    """Claim a job for a queue entry.

    @param run_id str - arq id of the queue entry
    @return bool - False if the job expired or belongs to another run
    """
    redis = await get_redis()
    key = _key(prefix, job_id)
    if not await redis.exists(key):
        return False
    current = await redis.hget(key, "run_id")
    if current and current != run_id:
        return False
    await beat(prefix, job_id)
    await redis.sadd(_ACTIVE_KEY, f"{prefix}:{job_id}")
    await update_job(prefix, job_id, run_id=run_id, run_try=job_try)
    return True


async def end_run(prefix: str, job_id: str, *, finished: bool) -> None:
    """Drop the heartbeat, and unlist the job if it is finished."""
    redis = await get_redis()
    await redis.delete(_alive_key(prefix, job_id))
    if finished:
        await redis.srem(_ACTIVE_KEY, f"{prefix}:{job_id}")


async def is_running(prefix: str, job_id: str) -> bool:
    redis = await get_redis()
    return bool(await redis.exists(_alive_key(prefix, job_id)))


async def _is_dead(prefix: str, job_id: str, data: dict) -> bool:
    """Whether a job lost its worker and arq will not run it again."""
    if data.get("status") != CrawlStatus.IN_PROGRESS.value or not data.get("run_id") or await is_running(prefix, job_id):
        return False
    redis = await get_redis()
    if int(data.get("run_try", 1)) < MAX_TRIES and await redis.exists(f"arq:job:{data['run_id']}"):
        return False
    return await redis.hget(_key(prefix, job_id), "status") == CrawlStatus.IN_PROGRESS.value


async def collect_dead_jobs() -> list[tuple[str, dict]]:
    """Mark jobs that lost their worker as failed and return their (prefix, fields)."""
    redis = await get_redis()
    dead = []
    for member in await redis.smembers(_ACTIVE_KEY):
        prefix, job_id = member.split(":")
        data = await redis.hgetall(_key(prefix, job_id))
        if await _is_dead(prefix, job_id, data):
            await update_job(prefix, job_id, status=CrawlStatus.FAILED, error=DEAD_ERROR)
            dead.append((prefix, data))
        elif data and data["status"] not in TERMINAL:
            continue
        await redis.srem(_ACTIVE_KEY, member)
    return dead


async def _create_job(prefix: str, fields: dict[str, Any], *, webhook_url: str | None = None) -> str:
    job_id = uuid.uuid4().hex[:12]
    redis = await get_redis()
    now = int(time.time())
    fields.update(
        {
            "job_id": job_id,
            "status": CrawlStatus.QUEUED.value,
            "error": "",
            "webhook_url": webhook_url or "",
            "created_at": now,
        }
    )
    await redis.hset(_key(prefix, job_id), mapping=fields)
    await redis.expire(_key(prefix, job_id), settings.job_ttl_seconds)

    index = _jobs_index(prefix)
    await redis.zadd(index, {job_id: now})
    await redis.zremrangebyscore(index, 0, now - max(_JOBS_INDEX_KEEP_S, 2 * settings.job_ttl_seconds))
    return job_id


async def list_jobs(prefix: str, *, page: int = 1, limit: int = 50) -> tuple[list[dict], int]:
    """List jobs, newest first.

    @return tuple - (job summaries, total number of jobs)
    """
    redis = await get_redis()
    index = _jobs_index(prefix)
    total = await redis.zcard(index)
    start = (page - 1) * limit
    job_ids = await redis.zrevrange(index, start, start + limit - 1)
    jobs = []
    for jid in job_ids:
        data = await redis.hgetall(_key(prefix, jid))
        if not data:
            await redis.zrem(index, jid)
            continue
        if await _is_dead(prefix, jid, data):
            data.update(status=CrawlStatus.FAILED.value, error=DEAD_ERROR)
        jobs.append(
            {
                "job_id": jid,
                "status": data.get("status", "unknown"),
                "created_at": int(data.get("created_at", 0) or 0),
                "error": data.get("error") or None,
            }
        )
    return jobs, total


async def cancel_job(prefix: str, job_id: str) -> bool:
    """Flag a job for cancellation.

    @return bool - False if the job is unknown or already over
    """
    if not JOB_ID_RE.match(job_id):
        return False
    redis = await get_redis()
    key = _key(prefix, job_id)
    data = await redis.hgetall(key)
    if not data or data.get("status") in TERMINAL or await _is_dead(prefix, job_id, data):
        return False
    await redis.hset(key, mapping={"cancel_requested": "1"})
    await redis.expire(key, settings.job_ttl_seconds)
    return True


async def is_cancel_requested(prefix: str, job_id: str) -> bool:
    redis = await get_redis()
    return (await redis.hget(_key(prefix, job_id), "cancel_requested")) == "1"


_DLQ_KEY = "pawgrab:dead_letter"
_DLQ_MAX = 1000


async def record_dead_letter(job_type: str, job_id: str, error: str, *, meta: dict | None = None) -> None:
    """Add a terminally failed job to the dead-letter list."""
    try:
        redis = await get_redis()
        entry = orjson.dumps(
            {
                "job_type": job_type,
                "job_id": job_id,
                "error": error[:2000],
                "ts": int(time.time()),
                "meta": meta or {},
            }
        ).decode()
        await redis.lpush(_DLQ_KEY, entry)
        await redis.ltrim(_DLQ_KEY, 0, _DLQ_MAX - 1)
    except Exception as exc:
        logger.warning("dead_letter_record_failed", job_id=job_id, error=str(exc))


async def get_dead_letters(limit: int = 100) -> list[dict]:
    """Return the most recent dead-lettered jobs."""
    redis = await get_redis()
    raw = await redis.lrange(_DLQ_KEY, 0, max(0, limit - 1))
    out = []
    for r in raw:
        try:
            out.append(orjson.loads(r))
        except orjson.JSONDecodeError:
            continue
    return out


async def _load_job(model: type[PaginatedJobResult], prefix: str, job_id: str, *counters: str, page: int, limit: int) -> PaginatedJobResult | None:
    """Read a job and one page of its results.

    @param counters str - integer fields to copy from the status hash
    """
    if not JOB_ID_RE.match(job_id):
        return None
    redis = await get_redis()
    data = await redis.hgetall(_key(prefix, job_id))
    if not data:
        return None
    if await _is_dead(prefix, job_id, data):
        data.update(status=CrawlStatus.FAILED.value, error=DEAD_ERROR)
    start = (page - 1) * limit
    raw = await redis.lrange(_results_key(prefix, job_id), start, start + limit - 1)
    total = await redis.llen(_results_key(prefix, job_id))
    results = []
    for r in raw:
        try:
            results.append(orjson.loads(r))
        except orjson.JSONDecodeError:
            logger.warning("corrupt_result", prefix=prefix, job_id=job_id)
    return model(
        job_id=data["job_id"],
        status=CrawlStatus(data["status"]),
        results=results,
        error=data.get("error") or None,
        page=page,
        limit=limit,
        total_results=total,
        has_next=(start + len(results)) < total,
        **{name: int(data.get(name, 0)) for name in counters},
    )


async def update_job(prefix: str, job_id: str, **fields: Any) -> None:
    """Write the fields that are not None and extend the job's lifetime."""
    updates = {k: v.value if hasattr(v, "value") else v for k, v in fields.items() if v is not None}
    if updates:
        redis = await get_redis()
        key = _key(prefix, job_id)
        await redis.hset(key, mapping=updates)
        await redis.expire(key, settings.job_ttl_seconds)


async def append_result(prefix: str, job_id: str, result_dict: dict) -> None:
    redis = await get_redis()
    key = _results_key(prefix, job_id)
    await redis.rpush(key, orjson.dumps(result_dict).decode())
    await redis.expire(key, settings.job_ttl_seconds)


async def clear_results(prefix: str, job_id: str) -> None:
    redis = await get_redis()
    await redis.delete(_results_key(prefix, job_id))


async def get_webhook_url(prefix: str, job_id: str) -> str | None:
    redis = await get_redis()
    url = await redis.hget(_key(prefix, job_id), "webhook_url")
    return url if url else None


async def create_job(
    url: str,
    max_pages: int,
    max_depth: int,
    formats: list[str],
    *,
    webhook_url: str | None = None,
) -> str:
    return await _create_job(
        "crawl",
        {
            "url": url,
            "max_pages": max_pages,
            "max_depth": max_depth,
            "formats": orjson.dumps(formats).decode(),
            "pages_scraped": 0,
        },
        webhook_url=webhook_url,
    )


async def create_batch_job(urls: list[str], formats: list[str], *, webhook_url: str | None = None) -> str:
    return await _create_job(
        "batch",
        {
            "urls": orjson.dumps(urls).decode(),
            "total_urls": len(urls),
            "formats": orjson.dumps(formats).decode(),
            "urls_scraped": 0,
        },
        webhook_url=webhook_url,
    )


async def create_batch_extract_job(urls: list[str], strategy: str, *, webhook_url: str | None = None) -> str:
    return await _create_job(
        "batch_extract",
        {
            "urls": orjson.dumps(urls).decode(),
            "total_urls": len(urls),
            "strategy": strategy,
            "urls_extracted": 0,
        },
        webhook_url=webhook_url,
    )


async def get_job(job_id: str, *, page: int = 1, limit: int = 50) -> CrawlJobStatus | None:
    return await _load_job(CrawlJobStatus, "crawl", job_id, "pages_scraped", page=page, limit=limit)


async def get_batch_job(job_id: str, *, page: int = 1, limit: int = 50) -> BatchJobStatus | None:
    return await _load_job(BatchJobStatus, "batch", job_id, "urls_scraped", "total_urls", page=page, limit=limit)


async def get_batch_extract_job(job_id: str, *, page: int = 1, limit: int = 50) -> BatchExtractJobStatus | None:
    return await _load_job(BatchExtractJobStatus, "batch_extract", job_id, "urls_extracted", "total_urls", page=page, limit=limit)


async def prepare_resume(job_id: str, run_id: str) -> None:
    """Reset a stopped crawl so that only queue entry *run_id* can pick it up."""
    await update_job("crawl", job_id, status=CrawlStatus.QUEUED, error="", cancel_requested="0", run_id=run_id)


def _checkpoint_key(job_id: str) -> str:
    return f"{_key('crawl', job_id)}:checkpoint"


async def save_checkpoint(job_id: str, *, visited: set[str], queue: list[tuple[str, int]], pages_scraped: int, cookie_jar: dict[str, str]) -> None:
    redis = await get_redis()
    await redis.set(
        _checkpoint_key(job_id),
        orjson.dumps(
            {
                "visited": list(visited),
                "queue": queue,
                "pages_scraped": pages_scraped,
                "cookie_jar": cookie_jar,
                "results": await redis.llen(_results_key("crawl", job_id)),
            }
        ).decode(),
        ex=settings.job_ttl_seconds,
    )


async def load_checkpoint(job_id: str) -> dict | None:
    """Restore a crawl's state and drop the results stored after it."""
    redis = await get_redis()
    raw = await redis.get(_checkpoint_key(job_id))
    if not raw:
        return None
    try:
        data = orjson.loads(raw)
        data["visited"] = set(data["visited"])
        data["queue"] = [tuple(q) for q in data["queue"]]
    except (orjson.JSONDecodeError, KeyError):
        return None
    if data.get("results"):
        await redis.ltrim(_results_key("crawl", job_id), 0, data["results"] - 1)
    return data


async def delete_checkpoint(job_id: str) -> None:
    redis = await get_redis()
    await redis.delete(_checkpoint_key(job_id))


def _pubsub_channel(job_id: str) -> str:
    return f"pawgrab:events:{job_id}"


async def publish_event(job_id: str, event_type: str, data: dict) -> None:
    redis = await get_redis()
    await redis.publish(_pubsub_channel(job_id), orjson.dumps({"type": event_type, **data}).decode())


async def subscribe_events(job_id: str):
    """Yield a job's event strings, or None as a heartbeat."""
    redis = await get_redis()
    pubsub = redis.pubsub()
    channel = _pubsub_channel(job_id)
    deadline = time.monotonic() + settings.sse_max_duration
    last_event = time.monotonic()
    try:
        await pubsub.subscribe(channel)
        while True:
            if time.monotonic() > deadline:
                logger.info("sse_max_duration_exceeded", job_id=job_id)
                break
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is not None and message["type"] == "message":
                data = message["data"]
                if isinstance(data, bytes):
                    data = data.decode()
                last_event = time.monotonic()
                yield data
                try:
                    parsed = orjson.loads(data)
                    if parsed.get("type") in TERMINAL:
                        break
                except orjson.JSONDecodeError:
                    pass
            elif (time.monotonic() - last_event) >= _HEARTBEAT_INTERVAL:
                last_event = time.monotonic()
                yield None
    finally:
        await pubsub.aclose()
