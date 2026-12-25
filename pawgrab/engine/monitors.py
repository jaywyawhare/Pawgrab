from __future__ import annotations

import asyncio

import orjson
import structlog

from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.config import settings
from pawgrab.engine import access, api_keys
from pawgrab.engine import monitor_store as store
from pawgrab.engine.monitor_targets import CHECKS, CheckError, judge
from pawgrab.engine.webhook import post_webhook
from pawgrab.exceptions import ErrorCode
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
_CONFIRM_DELAY_S = 3.0
_LOST_ERROR = {"code": ErrorCode.INTERNAL_ERROR, "message": "The worker stopped before the run finished"}


def _describe(exc: Exception) -> dict:
    """Error record of a failed run, without internal details."""
    match exc:
        case CheckError():
            return {"code": exc.code, "message": str(exc)}
        case SSRFError():
            return {"code": ErrorCode.VALIDATION_ERROR, "message": "URL blocked: target resolves to a private/internal address"}
        case PermissionError():
            return {"code": ErrorCode.ROBOTS_BLOCKED, "message": "Blocked by robots.txt"}
        case LLMNotConfiguredError():
            return {"code": ErrorCode.LLM_UNAVAILABLE, "message": "The LLM provider is not configured or rejects its API key"}
        case TimeoutError():
            return {"code": ErrorCode.TIMEOUT, "message": "The check timed out"}
    return {"code": ErrorCode.FETCH_FAILED, "message": f"The check failed: {type(exc).__name__}"}


async def _check(monitor: dict, snapshot: dict | None, pools: dict) -> dict:
    """Compare a target with its snapshot, reading it again before believing a difference.
    @return dict - snapshot, change and judgment, as finish_run takes them
    """
    target = monitor["target"]
    check = CHECKS[target["type"]]
    first = second = await check.capture(target, snapshot, pools)
    if snapshot is None:
        return {"snapshot": first}
    new, change = await asyncio.to_thread(check.compare, target, snapshot, first, second)
    if change:
        await asyncio.sleep(_CONFIRM_DELAY_S)
        second = await check.capture(target, snapshot, pools)
        new, change = await asyncio.to_thread(check.compare, target, snapshot, first, second)
    judgment = None
    if change and monitor["goal"]:
        change, judgment = await judge(monitor["goal"], target, change)
    return {"snapshot": new if new != snapshot else None, "change": change, "judgment": judgment}


async def execute_run(monitor_id: str, run_id: str, *, browser_pool: object | None, proxy_pool: object | None) -> list[str]:
    """Carry out a queued run and store its outcome.
    @return list - IDs of the webhook events to deliver
    """
    monitor = await store.begin_run(monitor_id, run_id)
    if monitor is None:
        return []
    try:
        key = await api_keys.get(monitor["owner"]) if monitor["owner"] else None
        if monitor["owner"] and key is None:
            raise CheckError("The API key of this monitor was revoked or has expired", ErrorCode.INVALID_API_KEY)
        with access.acting_as(key):
            async with asyncio.timeout(store.run_budget()):
                outcome = await _check(monitor, await store.get_snapshot(monitor_id), {"browser_pool": browser_pool, "proxy_pool": proxy_pool})
        orjson.dumps(outcome)
    except Exception as exc:
        logger.warning("monitor_run_failed", monitor_id=monitor_id, run_id=run_id, error=str(exc) or type(exc).__name__)
        outcome = {"error": _describe(exc)}
    return await store.finish_run(monitor_id, run_id, monitor["version"], **outcome)


async def enqueue_run(arq_pool, monitor_id: str, run_id: str) -> None:
    """Queue a claimed run; the queue ignores one that it already has."""
    await arq_pool.enqueue_job("monitor_job", monitor_id, run_id, _job_id=f"monitor:{run_id}")


async def run_due_monitors(arq_pool) -> int:
    """Queue the monitors that are due, and look after runs that got lost.
    @return int - number of runs queued
    """
    for run in await store.overdue_runs():
        monitor_id, run_id = run["monitor_id"], run["run_id"]
        if run["status"] == "queued" and await store.keep_queued(run):
            await enqueue_run(arq_pool, monitor_id, run_id)
            continue
        logger.error("monitor_run_lost", monitor_id=monitor_id, run_id=run_id)
        await store.finish_run(monitor_id, run_id, None, error=_LOST_ERROR)
    queued = 0
    for monitor_id, slot in await store.due_monitors():
        if run_id := await store.claim_run(monitor_id, "schedule", slot):
            await enqueue_run(arq_pool, monitor_id, run_id)
            queued += 1
    return queued


async def deliver_events(event_ids: list[str]) -> None:
    """Send webhook events. Each keeps its event_id over all attempts."""
    attempts = settings.webhook_retries + 1
    longest = attempts * settings.webhook_timeout + 2 ** (attempts + 1)

    async def deliver(event_id: str) -> None:
        event = await store.lease_event(event_id, longest)
        if event:
            delivered = await post_webhook(event["webhook_url"], event["payload"], owner=event["owner"], delivery_id=event_id)
            await store.settle_event(event, delivered=delivered)

    await asyncio.gather(*map(deliver, event_ids))


async def deliver_due_events() -> None:
    """Send the webhook events that are waiting for another attempt."""
    await deliver_events(await store.due_events())
