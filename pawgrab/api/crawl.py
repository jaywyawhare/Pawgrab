from __future__ import annotations

import uuid

import orjson
from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from pawgrab.api.jobs import cancel, encode, queue_errors, require_job
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import JOB_ID_RESPONSES, QUEUE_RESPONSES
from pawgrab.models.crawl import CrawlRequest, CrawlResponse, CrawlStatus
from pawgrab.queue.manager import TERMINAL, create_job, get_job, is_running, list_jobs, prepare_resume, subscribe_events
from pawgrab.queue.pool import get_arq_pool

router = APIRouter(tags=["Crawl"])

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _final_event(job) -> str:
    """The SSE event that closes a finished job's stream."""
    data = {"type": job.status.value, "pages_scraped": job.pages_scraped, **({"error": job.error} if job.error else {})}
    return f"event: {job.status.value}\ndata: {orjson.dumps(data).decode()}\n\n"


@router.post(
    "/crawl",
    response_model=CrawlResponse,
    status_code=202,
    responses={**JOB_ID_RESPONSES, **QUEUE_RESPONSES},
)
async def start_crawl(req: CrawlRequest):
    """Start an async crawl, or resume one, and return its job ID immediately."""
    url = str(req.url)
    formats = [f.value for f in req.formats]
    resume = False
    run_id = uuid.uuid4().hex

    if req.resume_job_id:
        job = await require_job(get_job, req.resume_job_id)
        if job.status == CrawlStatus.QUEUED or (job.status == CrawlStatus.IN_PROGRESS and await is_running("crawl", job.job_id)):
            raise PawgrabError(status_code=409, code=ErrorCode.VALIDATION_ERROR, message="Crawl is still running; cancel it or wait before resuming")
        job_id = req.resume_job_id
        resume = True
        await prepare_resume(job_id, run_id)
    else:
        webhook = str(req.webhook_url) if req.webhook_url else None
        async with queue_errors("crawl"):
            job_id = await create_job(url, req.max_pages, req.max_depth, formats, webhook_url=webhook)

    async with queue_errors("crawl", job_id):
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "crawl_job",
            job_id,
            url,
            req.max_pages,
            req.max_depth,
            orjson.dumps(formats).decode(),
            resume,
            req.strategy.value,
            encode(req.allowed_domains),
            encode(req.blocked_domains),
            encode(req.include_path_patterns),
            encode(req.exclude_path_patterns),
            encode(req.keywords),
            req.include_metadata,
            _job_id=run_id,
        )

    metrics.crawl_total.inc()
    return CrawlResponse(job_id=job_id, status=CrawlStatus.QUEUED, url=url)


@router.get("/crawl")
async def list_crawls(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Jobs per page"),
):
    """List crawl jobs (newest first) with their status."""
    jobs, total = await list_jobs("crawl", page=page, limit=limit)
    return {"jobs": jobs, "total": total, "page": page, "limit": limit, "has_next": page * limit < total}


@router.delete(
    "/crawl/{job_id}",
    responses=JOB_ID_RESPONSES,
)
async def cancel_crawl(job_id: str):
    """Request cancellation of a running crawl job (graceful stop between pages)."""
    return await cancel("crawl", job_id)


@router.get(
    "/crawl/{job_id}",
    responses=JOB_ID_RESPONSES,
)
async def get_crawl_status(
    job_id: str,
    page: int = Query(default=1, ge=1, description="Results page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Results per page"),
):
    """Get the current status and results of a crawl job."""
    return await require_job(get_job, job_id, page=page, limit=limit)


@router.get(
    "/crawl/{job_id}/stream",
    responses=JOB_ID_RESPONSES,
)
async def stream_crawl_events(job_id: str):
    """Stream real-time crawl progress via Server-Sent Events."""
    job = await require_job(get_job, job_id)

    async def _stream():
        if job.status in TERMINAL:
            yield _final_event(job)
            return
        async for event_data in subscribe_events(job_id):
            if event_data is None:
                current = await get_job(job_id)
                if current is not None and current.status in TERMINAL:
                    yield _final_event(current)
                    return
                yield ": heartbeat\n\n"
                continue
            try:
                parsed = orjson.loads(event_data)
                event_type = parsed.pop("type", "message")
                yield f"event: {event_type}\ndata: {orjson.dumps(parsed).decode()}\n\n"
            except orjson.JSONDecodeError:
                yield f"data: {event_data}\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
