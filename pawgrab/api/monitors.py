from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Path, Query

from pawgrab.api.jobs import paging
from pawgrab.engine import monitor_store as store
from pawgrab.engine.monitors import enqueue_run
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.monitors import (
    CreateMonitorRequest,
    MonitorChangeList,
    MonitorDetail,
    MonitorInfo,
    MonitorListResponse,
    MonitorRun,
    MonitorRunList,
    MonitorStatus,
    TargetType,
    UpdateMonitorRequest,
)
from pawgrab.queue.pool import get_arq_pool
from pawgrab.utils.url_safety import SSRFError, assert_public_url

logger = structlog.get_logger()
router = APIRouter(tags=["Monitors"], responses={503: {"model": ErrorResponse, "description": "Redis unavailable"}})
_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Monitor not found"}}
MonitorId = Annotated[str, Path(pattern="^[a-f0-9]{12}$")]
_PAGE = Query(default=1, ge=1, description="Page number")
_LIMIT = Query(default=25, ge=1, le=100, description="Items per page")


async def _require(monitor_id: str) -> dict:
    monitor = await store.get_monitor(monitor_id)
    if monitor is None:
        raise PawgrabError.not_found(monitor_id, "Monitor")
    return monitor


async def _check_urls(config: dict) -> None:
    """Refuse a target or webhook on a private address."""
    try:
        if url := (config.get("target") or {}).get("url"):
            await assert_public_url(url)
        if webhook := config.get("webhook_url"):
            await assert_public_url(webhook, target=False)
    except SSRFError:
        raise PawgrabError.private_url() from None


async def _start(monitor_id: str, trigger: str, slot: int | None = None) -> str | None:
    """Claim a run and queue it; if the queue does not answer, the worker picks the run up within minutes."""
    run_id = await store.claim_run(monitor_id, trigger, slot)
    if run_id:
        try:
            await enqueue_run(await get_arq_pool(), monitor_id, run_id)
        except Exception as exc:
            logger.warning("monitor_enqueue_failed", monitor_id=monitor_id, run_id=run_id, error=str(exc))
    return run_id


@router.post("/monitors", response_model=MonitorInfo, status_code=201, responses={409: {"model": ErrorResponse, "description": "Too many monitors"}})
async def create_monitor(req: CreateMonitorRequest):
    """Watch a page, a sitemap, extracted fields or a web search, and queue the first run.

    The first run stores a snapshot. Later runs compare with it on schedule, once a day by default.
    """
    config = req.model_dump(mode="json")
    await _check_urls(config)
    monitor_id = await store.create_monitor(config)
    if monitor_id is None:
        raise PawgrabError(409, ErrorCode.VALIDATION_ERROR, "Monitor limit reached; delete one or raise PAWGRAB_MONITORS_MAX")
    await _start(monitor_id, "schedule", (await _require(monitor_id))["next_run_at"])
    return await _require(monitor_id)


@router.get("/monitors", response_model=MonitorListResponse)
async def list_monitors(status: MonitorStatus | None = None, target_type: TargetType | None = None, page: int = _PAGE, limit: int = _LIMIT):
    """List monitors, newest first."""
    found = [m for m in await store.list_monitors() if (not status or m["status"] == status) and (not target_type or m["target"]["type"] == target_type)]
    return {"monitors": found[(page - 1) * limit : page * limit], **paging(len(found), page, limit)}


@router.get("/monitors/{monitor_id}", response_model=MonitorDetail, responses=_NOT_FOUND)
async def get_monitor(monitor_id: MonitorId, include_snapshot: bool = Query(default=False, description="Also return the stored snapshot")):
    """Get a monitor with its schedule and health."""
    monitor = await _require(monitor_id)
    return {**monitor, "snapshot": await store.get_snapshot(monitor_id) if include_snapshot else None}


@router.patch("/monitors/{monitor_id}", response_model=MonitorInfo, responses=_NOT_FOUND)
async def update_monitor(monitor_id: MonitorId, req: UpdateMonitorRequest):
    """Change, pause or resume a monitor. Fields left out keep their value.

    A new target starts a new baseline, which never counts as a change.
    """
    changes = req.model_dump(mode="json", include=req.model_fields_set)
    await _check_urls(changes)
    if not await store.update_monitor(monitor_id, changes):
        raise PawgrabError.not_found(monitor_id, "Monitor")
    return await _require(monitor_id)


@router.delete("/monitors/{monitor_id}", responses=_NOT_FOUND)
async def delete_monitor(monitor_id: MonitorId):
    """Delete a monitor with its snapshot, runs and changes."""
    await _require(monitor_id)
    if not await store.delete_monitor(monitor_id):
        raise PawgrabError.not_found(monitor_id, "Monitor")
    return {"success": True, "message": f"Monitor {monitor_id} deleted"}


@router.post("/monitors/{monitor_id}/run", response_model=MonitorRun, status_code=202, responses=_NOT_FOUND)
async def run_monitor(monitor_id: MonitorId):
    """Run a monitor now, paused or not, without moving its schedule. Returns the unfinished run if there is one."""
    await _require(monitor_id)
    run_id = await _start(monitor_id, "manual")
    run = await store.get_run(monitor_id, run_id) if run_id else None
    if run is None:
        raise PawgrabError.not_found(monitor_id, "Monitor")
    return run


@router.get("/monitors/{monitor_id}/runs", response_model=MonitorRunList, responses=_NOT_FOUND)
async def list_monitor_runs(monitor_id: MonitorId, page: int = _PAGE, limit: int = _LIMIT):
    """List a monitor's latest runs, newest first."""
    await _require(monitor_id)
    runs, total = await store.list_runs(monitor_id, page, limit)
    return {"runs": runs, **paging(total, page, limit)}


@router.get("/monitors/{monitor_id}/runs/{run_id}", response_model=MonitorRun, responses=_NOT_FOUND)
async def get_monitor_run(monitor_id: MonitorId, run_id: str):
    """Get one run of a monitor."""
    await _require(monitor_id)
    run = await store.get_run(monitor_id, run_id)
    if run is None:
        raise PawgrabError.not_found(run_id, "Run")
    return run


@router.get("/monitors/{monitor_id}/changes", response_model=MonitorChangeList, responses=_NOT_FOUND)
async def list_monitor_changes(monitor_id: MonitorId, page: int = _PAGE, limit: int = _LIMIT):
    """List a monitor's latest changes, newest first, with their diffs."""
    await _require(monitor_id)
    changes, total = await store.list_changes(monitor_id, page, limit)
    return {"changes": changes, **paging(total, page, limit)}
