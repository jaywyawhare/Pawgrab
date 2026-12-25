from collections import Counter

from fastapi import APIRouter, Query

from pawgrab.api.jobs import paging
from pawgrab.engine import access, activity
from pawgrab.engine.access import normalize_domain
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.access import ActivityEntry, ActivityResponse, QueueStatus
from pawgrab.queue import manager

router = APIRouter(tags=["Activity"])
_JOB_TYPES = ("crawl", "batch", "batch_extract", "agent")


@router.get("/activity", response_model=ActivityResponse)
async def list_activity(
    key_id: str | None = Query(default=None, max_length=100, description="Requests of one key; managed keys only ever see their own"),
    endpoint: str | None = Query(default=None, max_length=200, description="Route template, e.g. /scrape"),
    host: str | None = Query(default=None, max_length=253, description="Requests that read this host or its subdomains"),
    status: int | None = Query(default=None, ge=100, le=599),
    errors_only: bool = Query(default=False, description="Only responses with status 400 and above"),
    tag: str | None = Query(default=None, max_length=50),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
):
    """List recent requests, newest first. Send X-Pawgrab-Tags with a request to label it.

    Request and response bodies, URLs and credentials are never logged; only the last 2000 requests are kept.
    """
    try:
        host = normalize_domain(host) if host else None
    except ValueError as exc:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    entries, total = await activity.search(
        key_id=access.owner_id() or key_id,
        endpoint=endpoint,
        host=host,
        status=status,
        errors_only=errors_only,
        tag=tag,
        page=page,
        limit=limit,
    )
    return ActivityResponse(requests=[ActivityEntry(**e) for e in entries], **paging(total, page, limit))


@router.get("/queue/status", response_model=QueueStatus)
async def queue_status():
    """Show whether a worker is running and how many jobs are in each state. A managed key counts only its own jobs."""
    redis = await manager.get_redis()
    jobs = {kind: dict(Counter(await manager.recent_statuses(kind))) for kind in _JOB_TYPES}
    waiting = await redis.zcard("arq:queue") if access.current() is None else None
    return QueueStatus(worker_running=await manager.worker_seen(), waiting=waiting, jobs=jobs)
