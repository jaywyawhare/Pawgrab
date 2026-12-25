from __future__ import annotations

import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import orjson
import structlog
from croniter import croniter

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.models.monitors import MonitorStatus, RunStatus
from pawgrab.queue import manager

logger = structlog.get_logger()
_PREFIX = "pawgrab:monitors"
_INDEX = f"{_PREFIX}:index"
_DUE = f"{_PREFIX}:due"
_INFLIGHT = f"{_PREFIX}:inflight"
_OUTBOX = f"{_PREFIX}:outbox"
_EVENTS = f"{_PREFIX}:events"
_CONFIG_FIELDS = ("name", "target", "schedule", "goal", "webhook_url")
_KEEP_RUNS = 100
_KEEP_CHANGES = 50
_REQUEUE_S = 120
_QUEUE_LIMIT_S = 86_400
_RUN_GRACE_S = 120
_FIRST_RETRY_S = 60
_RETRY_DELAYS_S = (60, 300, 1800, 7200)
_BATCH = 200
_UNFINISHED = (RunStatus.QUEUED, RunStatus.RUNNING)


def _key(monitor_id: str, part: str = "") -> str:
    return f"{_PREFIX}:{monitor_id}{part and ':' + part}"


def _dump(value) -> str:
    return orjson.dumps(value).decode()


def run_budget() -> float:
    """Seconds a run may take, leaving the worker time to store and announce the outcome."""
    return settings.worker_job_timeout * 0.6


def next_run_time(schedule: dict, after: int) -> int:
    """First slot of a schedule that is still to come, counted from the slot *after*."""
    now = int(time.time())
    if schedule.get("cron"):
        return int(croniter(schedule["cron"], datetime.fromtimestamp(now, ZoneInfo(schedule["timezone"]))).get_next(float))
    step = schedule["interval_minutes"] * 60
    return after + step * max(1, (now - after) // step + 1)


def _decode(monitor_id: str, data: dict, active_run_id: str | None) -> dict:
    """A stored monitor as MonitorInfo fields, plus its version."""
    numbers = {name: int(data[name]) if data.get(name) else None for name in ("next_run_at", "last_run_at", "last_change_at", "baseline_at")}
    return {
        **orjson.loads(data["config"]),
        **numbers,
        "monitor_id": monitor_id,
        "owner": data.get("owner", ""),
        "status": data["status"],
        "version": int(data["version"]),
        "created_at": int(data["created_at"]),
        "updated_at": int(data["updated_at"]),
        "consecutive_failures": int(data.get("consecutive_failures", 0)),
        "last_error": orjson.loads(data["last_error"]) if data.get("last_error") else None,
        "undelivered_events": int(data.get("undelivered_events", 0)),
        "active_run_id": active_run_id,
    }


async def create_monitor(config: dict) -> str | None:
    """Store a monitor that is due at once.
    @return str - its ID, or None when PAWGRAB_MONITORS_MAX is reached
    """
    redis = await manager.get_redis()
    monitor_id, now = uuid.uuid4().hex[:12], time.time()

    async def store(pipe) -> bool:
        if await pipe.zcard(_INDEX) >= settings.monitors_max:
            return False
        fields = {
            "config": _dump(config),
            "owner": access.owner_id(),
            "version": 1,
            "status": MonitorStatus.ACTIVE.value,
            "created_at": int(now),
            "updated_at": int(now),
            "next_run_at": int(now),
        }
        pipe.multi()
        pipe.hset(_key(monitor_id), mapping=fields)
        pipe.zadd(_INDEX, {monitor_id: now})
        pipe.zadd(_DUE, {monitor_id: int(now)})
        return True

    return monitor_id if await redis.transaction(store, _INDEX, value_from_callable=True) else None


async def get_monitor(monitor_id: str) -> dict | None:
    redis = await manager.get_redis()
    data = await redis.hgetall(_key(monitor_id))
    return _decode(monitor_id, data, await redis.get(_key(monitor_id, "active"))) if data and access.owns(data.get("owner", "")) else None


async def list_monitors() -> list[dict]:
    """The caller's monitors, newest first."""
    redis = await manager.get_redis()
    ids = await redis.zrevrange(_INDEX, 0, -1)
    pipe = redis.pipeline(transaction=False)
    for monitor_id in ids:
        pipe.hgetall(_key(monitor_id))
        pipe.get(_key(monitor_id, "active"))
    replies = await pipe.execute()
    return [_decode(monitor_id, data, active) for monitor_id, data, active in zip(ids, replies[::2], replies[1::2], strict=True) if data and access.owns(data.get("owner", ""))]


async def get_snapshot(monitor_id: str) -> dict | None:
    raw = await (await manager.get_redis()).get(_key(monitor_id, "snapshot"))
    return orjson.loads(raw) if raw else None


async def update_monitor(monitor_id: str, changes: dict) -> bool:
    """Apply changed fields. A new target drops the snapshot; a new target or a resume makes the monitor due at once.
    @return bool - whether the monitor exists
    """
    redis = await manager.get_redis()

    async def apply(pipe) -> bool:
        data = await pipe.hgetall(_key(monitor_id))
        if not data or not access.owns(data.get("owner", "")):
            return False
        old = orjson.loads(data["config"])
        config = {**old, **{name: changes[name] for name in _CONFIG_FIELDS if name in changes}}
        status = changes.get("status", data["status"])
        now = int(time.time())
        retarget = config["target"] != old["target"]
        due = int(data["next_run_at"]) if data.get("next_run_at") else None
        if status == MonitorStatus.PAUSED:
            due = None
        elif retarget or due is None:
            due = now
        elif config["schedule"] != old["schedule"]:
            due = next_run_time(config["schedule"], now)
        fields = {"config": _dump(config), "status": status, "updated_at": now, "next_run_at": due or ""}
        pipe.multi()
        if retarget:
            fields.update(version=int(data["version"]) + 1, baseline_at="", consecutive_failures=0, last_error="")
            pipe.delete(_key(monitor_id, "snapshot"))
        pipe.hset(_key(monitor_id), mapping=fields)
        if due:
            pipe.zadd(_DUE, {monitor_id: due})
        else:
            pipe.zrem(_DUE, monitor_id)
        return True

    return await redis.transaction(apply, _key(monitor_id), value_from_callable=True)


async def delete_monitor(monitor_id: str) -> bool:
    """Delete a monitor with its snapshot and history."""
    redis = await manager.get_redis()

    async def remove(pipe) -> bool:
        found = await pipe.exists(_key(monitor_id))
        pipe.multi()
        pipe.delete(_key(monitor_id), *(_key(monitor_id, part) for part in ("snapshot", "runs", "run_index", "changes", "active")))
        pipe.zrem(_INDEX, monitor_id)
        pipe.zrem(_DUE, monitor_id)
        return bool(found)

    return await redis.transaction(remove, _key(monitor_id), value_from_callable=True)


async def claim_run(monitor_id: str, trigger: str, slot: int | None = None) -> str | None:
    """Create a queued run, unless one is unfinished already.
    @param slot int - scheduled time being served; it is moved on in the same transaction, so that no slot runs twice
    @return str - ID of the unfinished run, or None when the monitor or the slot is gone
    """
    redis = await manager.get_redis()
    run_id = uuid.uuid4().hex[:12]

    async def claim(pipe) -> str | None:
        data = await pipe.hgetall(_key(monitor_id))
        if not data or (slot is not None and data.get("next_run_at") != str(slot)):
            return None
        active = await pipe.get(_key(monitor_id, "active"))
        expired = await pipe.zrange(_key(monitor_id, "run_index"), 0, -_KEEP_RUNS)
        pipe.multi()
        if slot is not None:
            due = next_run_time(orjson.loads(data["config"])["schedule"], slot)
            pipe.hset(_key(monitor_id), "next_run_at", due)
            pipe.zadd(_DUE, {monitor_id: due})
        if active:
            return active
        now = time.time()
        run = {"run_id": run_id, "monitor_id": monitor_id, "trigger": trigger, "status": RunStatus.QUEUED, "created_at": int(now)}
        pipe.set(_key(monitor_id, "active"), run_id)
        pipe.hset(_key(monitor_id, "runs"), run_id, _dump(run))
        pipe.zadd(_key(monitor_id, "run_index"), {run_id: now})
        pipe.zadd(_INFLIGHT, {f"{monitor_id}:{run_id}": now + _REQUEUE_S})
        if expired:
            pipe.hdel(_key(monitor_id, "runs"), *expired)
            pipe.zrem(_key(monitor_id, "run_index"), *expired)
        return run_id

    return await redis.transaction(claim, _key(monitor_id), _key(monitor_id, "active"), value_from_callable=True)


async def due_monitors() -> list[tuple[str, int]]:
    """Monitors whose time has come, with the slot to serve."""
    redis = await manager.get_redis()
    found = await redis.zrangebyscore(_DUE, 0, int(time.time()), start=0, num=_BATCH, withscores=True)
    return [(monitor_id, int(slot)) for monitor_id, slot in found]


async def overdue_runs() -> list[dict]:
    """Unfinished runs past their deadline: lost by the queue or by their worker."""
    redis = await manager.get_redis()
    runs = []
    for member in await redis.zrangebyscore(_INFLIGHT, 0, time.time(), start=0, num=_BATCH):
        run = await get_run(*member.split(":"))
        if run and run["status"] in _UNFINISHED:
            runs.append(run)
        else:
            await redis.zrem(_INFLIGHT, member)
    return runs


async def keep_queued(run: dict) -> bool:
    """Give a queued run more time.
    @return bool - False once it has waited too long
    """
    if time.time() - run["created_at"] > _QUEUE_LIMIT_S:
        return False
    redis = await manager.get_redis()
    await redis.zadd(_INFLIGHT, {f"{run['monitor_id']}:{run['run_id']}": time.time() + _REQUEUE_S}, xx=True)
    return True


async def begin_run(monitor_id: str, run_id: str) -> dict | None:
    """Mark a run as running.
    @return dict - its monitor, or None when the run is over or must not start
    """
    redis = await manager.get_redis()

    async def begin(pipe) -> dict | None:
        data = await pipe.hgetall(_key(monitor_id))
        if not data or await pipe.get(_key(monitor_id, "active")) != run_id:
            return None
        run = orjson.loads(await pipe.hget(_key(monitor_id, "runs"), run_id))
        paused = run["trigger"] == "schedule" and data["status"] == MonitorStatus.PAUSED
        now = time.time()
        run.update({"status": RunStatus.SKIPPED, "finished_at": int(now)} if paused else {"status": RunStatus.RUNNING, "started_at": int(now)})
        pipe.multi()
        pipe.hset(_key(monitor_id, "runs"), run_id, _dump(run))
        if paused:
            pipe.delete(_key(monitor_id, "active"))
            pipe.zrem(_INFLIGHT, f"{monitor_id}:{run_id}")
            return None
        pipe.zadd(_INFLIGHT, {f"{monitor_id}:{run_id}": now + run_budget() + _RUN_GRACE_S})
        return _decode(monitor_id, data, run_id)

    return await redis.transaction(begin, _key(monitor_id), _key(monitor_id, "active"), value_from_callable=True)


async def finish_run(
    monitor_id: str,
    run_id: str,
    version: int | None,
    *,
    snapshot: dict | None = None,
    change: dict | None = None,
    judgment: dict | None = None,
    error: dict | None = None,
) -> list[str]:
    """Store a run's outcome in one transaction, at most once.

    @param version int - monitor version the run worked on; the outcome is dropped if the target has changed since
    @param snapshot dict - new snapshot, None to keep the stored one
    @param error dict - why the run failed; a failed run never touches the snapshot
    @return list - IDs of the webhook events to deliver
    """
    redis = await manager.get_redis()

    async def finish(pipe) -> list[str]:
        data = await pipe.hgetall(_key(monitor_id))
        if not data or await pipe.get(_key(monitor_id, "active")) != run_id:
            return []
        run = orjson.loads(await pipe.hget(_key(monitor_id, "runs"), run_id))
        now = int(time.time())
        run["finished_at"] = now
        outdated = version is not None and version != int(data["version"])
        failures = int(data.get("consecutive_failures", 0))
        fields: dict = {"last_run_at": now}
        events: list[dict] = []
        new_snapshot, new_change = (None, None) if outdated or error else (snapshot, change)

        def announce(kind: str, **details) -> None:
            config = orjson.loads(data["config"])
            if config["webhook_url"]:
                event = {"event_id": uuid.uuid4().hex, "event": f"monitor.{kind}", "monitor_id": monitor_id, "monitor_name": config["name"]}
                events.append({**event, "target": config["target"], "run_id": run_id, "created_at": now, "change": None, "error": None, **details})

        if outdated:
            run["status"] = RunStatus.SKIPPED
            if data["status"] == MonitorStatus.ACTIVE:
                fields["next_run_at"] = now
        elif error:
            run.update(status=RunStatus.FAILED, error=error)
            fields.update(consecutive_failures=failures + 1, last_error=_dump(error))
            if not failures:
                announce("failed", error=error)
        else:
            run.update(status=RunStatus.COMPLETED, baseline=not data.get("baseline_at"), judgment=judgment)
            fields.update(consecutive_failures=0, last_error="")
            if failures:
                announce("recovered")
            if new_snapshot is not None:
                fields["baseline_at"] = now
            if new_change:
                target_type = orjson.loads(data["config"])["target"]["type"]
                origin = {"change_id": uuid.uuid4().hex[:12], "monitor_id": monitor_id, "run_id": run_id, "detected_at": now, "target_type": target_type}
                new_change = {**new_change, **origin, "judgment": judgment}
                run["change_id"] = new_change["change_id"]
                fields["last_change_at"] = now
                announce("changed", change=new_change)

        pipe.multi()
        pipe.hset(_key(monitor_id), mapping=fields)
        pipe.hset(_key(monitor_id, "runs"), run_id, _dump(run))
        pipe.delete(_key(monitor_id, "active"))
        pipe.zrem(_INFLIGHT, f"{monitor_id}:{run_id}")
        if "next_run_at" in fields:
            pipe.zadd(_DUE, {monitor_id: now})
        if new_snapshot is not None:
            pipe.set(_key(monitor_id, "snapshot"), _dump(new_snapshot))
        if new_change:
            pipe.lpush(_key(monitor_id, "changes"), _dump(new_change))
            pipe.ltrim(_key(monitor_id, "changes"), 0, _KEEP_CHANGES - 1)
        for event in events:
            pipe.hset(_EVENTS, event["event_id"], _dump({"attempts": 0, "payload": event}))
            pipe.zadd(_OUTBOX, {event["event_id"]: time.time() + _FIRST_RETRY_S})
        return [event["event_id"] for event in events]

    return await redis.transaction(finish, _key(monitor_id), _key(monitor_id, "active"), value_from_callable=True)


async def get_run(monitor_id: str, run_id: str) -> dict | None:
    raw = await (await manager.get_redis()).hget(_key(monitor_id, "runs"), run_id)
    return orjson.loads(raw) if raw else None


async def list_runs(monitor_id: str, page: int, limit: int) -> tuple[list[dict], int]:
    """One page of a monitor's runs, newest first, and their total."""
    redis = await manager.get_redis()
    index, start = _key(monitor_id, "run_index"), (page - 1) * limit
    ids = await redis.zrevrange(index, start, start + limit - 1)
    raw = await redis.hmget(_key(monitor_id, "runs"), *ids) if ids else []
    return [orjson.loads(run) for run in raw if run], await redis.zcard(index)


async def list_changes(monitor_id: str, page: int, limit: int) -> tuple[list[dict], int]:
    """One page of a monitor's changes, newest first, and their total."""
    redis = await manager.get_redis()
    key, start = _key(monitor_id, "changes"), (page - 1) * limit
    return [orjson.loads(raw) for raw in await redis.lrange(key, start, start + limit - 1)], await redis.llen(key)


async def due_events() -> list[str]:
    """Webhook events waiting for another attempt."""
    redis = await manager.get_redis()
    return await redis.zrangebyscore(_OUTBOX, 0, time.time(), start=0, num=20)


async def lease_event(event_id: str, seconds: int) -> dict | None:
    """Take a webhook event for delivery, so that no other worker sends it meanwhile.
    @return dict - payload, attempts and the monitor's current webhook_url; None when there is nothing to send
    """
    redis = await manager.get_redis()
    if not await redis.set(f"{_EVENTS}:{event_id}:lease", "1", nx=True, ex=seconds):
        return None
    raw = await redis.hget(_EVENTS, event_id)
    event = orjson.loads(raw) if raw else None
    monitor = await get_monitor(event["payload"]["monitor_id"]) if event else None
    if monitor and monitor["webhook_url"]:
        return {**event, "webhook_url": monitor["webhook_url"], "owner": monitor["owner"]}
    await _drop_event(redis, event_id)
    return None


async def _drop_event(redis, event_id: str) -> None:
    await redis.hdel(_EVENTS, event_id)
    await redis.zrem(_OUTBOX, event_id)
    await redis.delete(f"{_EVENTS}:{event_id}:lease")


async def settle_event(event: dict, *, delivered: bool) -> None:
    """Forget a delivered event, or schedule its next attempt until none are left."""
    redis = await manager.get_redis()
    event_id, monitor_id = event["payload"]["event_id"], event["payload"]["monitor_id"]
    attempts = event["attempts"] + 1
    if not delivered and attempts <= len(_RETRY_DELAYS_S):
        await redis.hset(_EVENTS, event_id, _dump({"attempts": attempts, "payload": event["payload"]}))
        await redis.zadd(_OUTBOX, {event_id: time.time() + _RETRY_DELAYS_S[attempts - 1]})
        await redis.delete(f"{_EVENTS}:{event_id}:lease")
        return
    await _drop_event(redis, event_id)

    async def count(pipe) -> None:
        found = await pipe.exists(_key(monitor_id))
        pipe.multi()
        if found and delivered:
            pipe.hset(_key(monitor_id), "undelivered_events", 0)
        elif found:
            pipe.hincrby(_key(monitor_id), "undelivered_events", 1)

    await redis.transaction(count, _key(monitor_id))
    if not delivered:
        logger.warning("monitor_event_given_up", monitor_id=monitor_id, event_id=event_id)
