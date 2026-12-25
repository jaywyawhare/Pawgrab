from __future__ import annotations

import uuid

import orjson
import structlog
from fastapi import APIRouter, Query

from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.api.jobs import cancel, encode, event_stream, job_fields, paging, queue_errors, require_job
from pawgrab.engine import profiles
from pawgrab.engine.crawl_plan import plan_crawl
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import JOB_ID_RESPONSES, QUEUE_RESPONSES, ErrorResponse
from pawgrab.models.crawl import ActiveCrawlsResponse, CrawlOptions, CrawlPreviewRequest, CrawlPreviewResponse, CrawlRequest, CrawlResponse, CrawlSettings, CrawlStatus
from pawgrab.queue.manager import TERMINAL, create_job, get_job, is_running, list_jobs, prepare_resume, subscribe_events, update_job
from pawgrab.queue.pool import get_arq_pool
from pawgrab.queue.records import active_crawls, get_field
from pawgrab.utils.url_safety import SSRFError, assert_allowed_target, shares_credentials

logger = structlog.get_logger()
router = APIRouter(tags=["Crawl"])


def _final_event(job) -> str:
    """The SSE event that closes a finished job's stream."""
    data = {"type": job.status.value, "pages_scraped": job.pages_scraped, **({"error": job.error} if job.error else {})}
    return f"event: {job.status.value}\ndata: {orjson.dumps(data).decode()}\n\n"


async def _plan(url: str, prompt: str) -> CrawlSettings:
    """Generate crawl settings, reporting LLM trouble as an API error."""
    try:
        return await plan_crawl(url, prompt)
    except SSRFError:
        raise PawgrabError.private_url() from None
    except LLMNotConfiguredError as exc:
        raise PawgrabError(status_code=503, code=ErrorCode.LLM_UNAVAILABLE, message="prompt requires a configured LLM provider") from exc
    except Exception as exc:
        logger.warning("crawl_plan_failed", url=url, error=str(exc))
        raise PawgrabError(status_code=502, code=ErrorCode.EXTRACTION_FAILED, message=f"Could not turn the prompt into crawl settings: {type(exc).__name__}") from exc


@router.post(
    "/crawl/preview",
    response_model=CrawlPreviewResponse,
    responses={502: {"model": ErrorResponse, "description": "The LLM failed"}, 503: {"model": ErrorResponse, "description": "No LLM provider configured"}},
)
async def preview_crawl(req: CrawlPreviewRequest):
    """Show the crawl settings a prompt would produce, without crawling."""
    url = str(req.url)
    return CrawlPreviewResponse(url=url, settings=await _plan(url, req.prompt))


@router.get("/crawl/active", response_model=ActiveCrawlsResponse)
async def list_active_crawls(limit: int = Query(default=50, ge=1, le=200, description="Crawls to return")):
    """List the crawls that are queued or running, newest first."""
    crawls, total = await active_crawls(limit)
    return ActiveCrawlsResponse(crawls=crawls, total=total)


@router.post(
    "/crawl",
    response_model=CrawlResponse,
    status_code=202,
    responses={
        **JOB_ID_RESPONSES,
        **QUEUE_RESPONSES,
        409: {"model": ErrorResponse, "description": "The crawl to resume is still running"},
        502: {"model": ErrorResponse, "description": "The LLM failed on the prompt"},
    },
)
async def start_crawl(req: CrawlRequest):
    """Start an async crawl, or resume one, and return its job ID immediately."""
    url = str(req.url)
    assert_allowed_target(url)
    formats = [f.value for f in req.formats]
    generated: CrawlSettings | None = None
    if req.prompt:
        planned = (await _plan(url, req.prompt)).model_dump(exclude_none=True, exclude=req.model_fields_set)
        generated = CrawlSettings(**planned)
        req = req.model_copy(update=planned)
    extra = job_fields(req, CrawlOptions, req.webhook_events)
    resume = False
    run_id = uuid.uuid4().hex
    if profile := req.profile or req.scrape_options.profile:
        await profiles.info(profile)

    if req.resume_job_id:
        job = await require_job(get_job, req.resume_job_id)
        if job.status == CrawlStatus.QUEUED or (job.status == CrawlStatus.IN_PROGRESS and await is_running("crawl", job.job_id)):
            raise PawgrabError(status_code=409, code=ErrorCode.VALIDATION_ERROR, message="Crawl is still running; cancel it or wait before resuming")
        job_id = req.resume_job_id
        resume = True
        await prepare_resume(job_id, run_id)
        options = orjson.loads(extra["options"])
        if shares_credentials(await get_field("crawl", job_id, "url") or "", url):
            options = {**orjson.loads(await get_field("crawl", job_id, "options") or "{}"), **options}
        await update_job("crawl", job_id, max_pages=req.max_pages, max_depth=req.max_depth, **{**extra, "options": orjson.dumps(options).decode()})
    else:
        webhook = str(req.webhook_url) if req.webhook_url else None
        async with queue_errors("crawl"):
            job_id = await create_job(url, req.max_pages, req.max_depth, formats, webhook_url=webhook, extra=extra)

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
            **({"profile": req.profile} if req.profile else {}),
        )

    metrics.crawl_total.inc()
    return CrawlResponse(job_id=job_id, status=CrawlStatus.QUEUED, url=url, settings=generated)


@router.get("/crawl")
async def list_crawls(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Jobs per page"),
):
    """List crawl jobs (newest first) with their status."""
    jobs, total = await list_jobs("crawl", page=page, limit=limit)
    return {"jobs": jobs, **paging(total, page, limit)}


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

    return event_stream(_stream())
