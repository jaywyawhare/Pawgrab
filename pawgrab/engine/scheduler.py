from __future__ import annotations

import time
import uuid

import orjson
import structlog
from croniter import croniter

from pawgrab.engine import access, api_keys
from pawgrab.engine.metrics import metrics
from pawgrab.models.crawl import CrawlStatus
from pawgrab.queue import manager

logger = structlog.get_logger()
_SCHEDULE_PREFIX = "pawgrab:schedule:"
_SCHEDULES_SET = "pawgrab:schedules"
_MAX_SCHEDULES = 500


def _key(schedule_id: str) -> str:
    return f"{_SCHEDULE_PREFIX}{schedule_id}"


def _deserialize_schedule(data: dict) -> dict:
    """Convert a raw Redis hash dict into a typed schedule dict."""
    return {
        "schedule_id": data["schedule_id"],
        "url": data["url"],
        "cron": data["cron"],
        "max_pages": int(data.get("max_pages", 10)),
        "max_depth": int(data.get("max_depth", 3)),
        "formats": orjson.loads(data.get("formats", '["markdown"]')),
        "webhook_url": data.get("webhook_url") or None,
        "strategy": data.get("strategy", "bfs"),
        "created_at": int(data.get("created_at", 0)),
        "last_run": int(data.get("last_run", 0)),
        "next_run": int(data.get("next_run", 0)),
        "run_count": int(data.get("run_count", 0)),
        "enabled": data.get("enabled") == "1",
        "owner": data.get("owner", ""),
        "last_job_id": data.get("last_job_id") or None,
    }


def validate_cron(cron: str) -> None:
    """Raise ValueError if a cron expression is invalid or never matches a date."""
    if not croniter.is_valid(cron):
        raise ValueError(f"Invalid cron expression: {cron!r}")
    try:
        croniter(cron, time.time()).get_next(float)
    except ValueError as exc:
        raise ValueError(f"Cron expression never matches a date: {cron!r}") from exc


async def create_schedule(
    *,
    url: str,
    cron: str,
    max_pages: int = 10,
    max_depth: int = 3,
    formats: list[str] | None = None,
    webhook_url: str | None = None,
    strategy: str = "bfs",
) -> str:
    """Store a schedule and return its ID. Raises ValueError on a bad cron expression or one schedule too many."""
    validate_cron(cron)
    if sum(schedule["owner"] == access.owner_id() for schedule in await list_schedules()) >= _MAX_SCHEDULES:
        raise ValueError(f"The limit of {_MAX_SCHEDULES} schedules is reached; delete one first")
    schedule_id = uuid.uuid4().hex[:12]
    redis = await manager.get_redis()
    data = {
        "schedule_id": schedule_id,
        "url": url,
        "cron": cron,
        "max_pages": str(max_pages),
        "max_depth": str(max_depth),
        "formats": orjson.dumps(formats or ["markdown"]).decode(),
        "webhook_url": webhook_url or "",
        "strategy": strategy,
        "created_at": str(int(time.time())),
        "last_run": "0",
        "next_run": str(_next_cron_time(cron)),
        "run_count": "0",
        "enabled": "1",
        "owner": access.owner_id(),
    }
    await redis.hset(_key(schedule_id), mapping=data)
    await redis.sadd(_SCHEDULES_SET, schedule_id)
    logger.info("schedule_created", schedule_id=schedule_id, cron=cron, url=url)
    return schedule_id


async def get_schedule(schedule_id: str) -> dict | None:
    redis = await manager.get_redis()
    data = await redis.hgetall(_key(schedule_id))
    return _deserialize_schedule(data) if data and access.owns(data.get("owner")) else None


async def list_schedules() -> list[dict]:
    result = []
    for data in await manager.load_listed(_SCHEDULES_SET, _key):
        if not access.owns(data.get("owner")):
            continue
        try:
            result.append(_deserialize_schedule(data))
        except Exception:
            continue
    return sorted(result, key=lambda s: s["created_at"], reverse=True)


async def delete_schedule(schedule_id: str) -> bool:
    if access.current() is not None and await get_schedule(schedule_id) is None:
        return False
    redis = await manager.get_redis()
    deleted = await redis.delete(_key(schedule_id))
    await redis.srem(_SCHEDULES_SET, schedule_id)
    return bool(deleted)


async def update_schedule_run(schedule_id: str, cron: str, *, job_id: str | None = None, skipped: bool = False) -> None:
    """Move next_run forward, and record the run unless this slot was skipped."""
    redis = await manager.get_redis()
    key = _key(schedule_id)
    if not await redis.exists(key):
        return
    fields = {"next_run": str(_next_cron_time(cron))}
    if not skipped:
        fields["last_run"] = str(int(time.time()))
    if job_id:
        fields["last_job_id"] = job_id
    await redis.hset(key, mapping=fields)
    if not skipped:
        await redis.hincrby(key, "run_count", 1)


def _next_cron_time(cron_expr: str) -> int:
    """Next run time as a Unix timestamp; an unreadable expression runs hourly."""
    try:
        return int(croniter(cron_expr, time.time()).get_next(float))
    except Exception:
        logger.warning("invalid_cron_expression", cron=cron_expr, fallback="1h")
        return int(time.time()) + 3600


def _lease_key(schedule: dict) -> str:
    return f"{_SCHEDULE_PREFIX}lease:{schedule['schedule_id']}:{schedule['next_run']}"


async def get_due_schedules() -> list[dict]:
    """Claim and return the schedules that are due, each slot at most once."""
    now = int(time.time())
    schedules = await list_schedules()
    redis = await manager.get_redis()
    due = []
    for s in schedules:
        if not (s["enabled"] and s["next_run"] <= now):
            continue
        claimed = await redis.set(_lease_key(s), "1", nx=True, ex=3600)
        if claimed:
            due.append(s)
    return due


async def run_due_schedules(arq_pool) -> int:
    """Enqueue a crawl for every due schedule whose previous crawl has ended.

    @return int - number of crawls started
    """
    started = 0
    for s in await get_due_schedules():
        job_id = None
        try:
            previous = await manager.get_job(s["last_job_id"], limit=1) if s["last_job_id"] else None
            owner = await api_keys.get(s["owner"]) if s["owner"] else None
            running = previous and previous.status not in manager.TERMINAL
            if running or (s["owner"] and owner is None):
                reason = "still_running" if running else "key_inactive"
                logger.warning(f"schedule_skipped_{reason}", schedule_id=s["schedule_id"], job_id=s["last_job_id"], key_id=s["owner"])
                await update_schedule_run(s["schedule_id"], s["cron"], skipped=True)
                continue
            with access.acting_as(owner):
                job_id = await manager.create_job(s["url"], s["max_pages"], s["max_depth"], s["formats"], webhook_url=s["webhook_url"])
            await arq_pool.enqueue_job(
                "crawl_job",
                job_id,
                s["url"],
                s["max_pages"],
                s["max_depth"],
                orjson.dumps(s["formats"]).decode(),
                False,
                s["strategy"],
            )
        except Exception as exc:
            logger.error("schedule_run_failed", schedule_id=s["schedule_id"], error=str(exc))
            try:
                if job_id:
                    await manager.update_job("crawl", job_id, status=CrawlStatus.FAILED, error="Could not be queued")
                await (await manager.get_redis()).delete(_lease_key(s))
            except Exception:
                pass
            continue
        started += 1
        metrics.crawl_total.inc()
        await update_schedule_run(s["schedule_id"], s["cron"], job_id=job_id)
        logger.info("schedule_started", schedule_id=s["schedule_id"], job_id=job_id)
    return started
