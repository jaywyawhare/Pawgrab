from __future__ import annotations

import orjson
from fastapi import APIRouter, Query

from pawgrab.api.jobs import cancel, encode, job_fields, queue_errors, require_job
from pawgrab.engine import profiles
from pawgrab.engine.activity import note_target
from pawgrab.engine.metrics import metrics
from pawgrab.models.batch import BatchJobStatus, BatchOptions, BatchScrapeRequest, BatchScrapeResponse
from pawgrab.models.batch_extract import (
    BatchExtractJobStatus,
    BatchExtractRequest,
    BatchExtractResponse,
)
from pawgrab.models.common import JOB_ID_RESPONSES, QUEUE_RESPONSES, JobStatus
from pawgrab.queue.manager import create_batch_extract_job, create_batch_job, get_batch_extract_job, get_batch_job
from pawgrab.queue.pool import get_arq_pool
from pawgrab.queue.records import append_errors, error_entry

router = APIRouter(tags=["Batch"])


@router.post(
    "/batch/scrape",
    response_model=BatchScrapeResponse,
    status_code=202,
    responses=QUEUE_RESPONSES,
)
async def start_batch_scrape(req: BatchScrapeRequest):
    """Start an async batch scrape and return its job ID. Poll GET /batch/{job_id} for results."""
    urls = [str(u) for u in req.urls]
    for url in urls:
        note_target(url)
    formats = [f.value for f in req.formats]
    extra = job_fields(req, BatchOptions, req.webhook_events)
    if req.scrape_options.profile:
        await profiles.info(req.scrape_options.profile)
    webhook = str(req.webhook_url) if req.webhook_url else None

    async with queue_errors("batch"):
        job_id = await create_batch_job(urls, formats, webhook_url=webhook, extra=extra)
    async with queue_errors("batch", job_id):
        if req._invalid_urls:
            await append_errors("batch", job_id, *[error_entry(bad.url, ValueError(bad.error)) for bad in req._invalid_urls])
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "batch_scrape_job",
            job_id,
            orjson.dumps(urls).decode(),
            orjson.dumps(formats).decode(),
            req.include_metadata,
            req.wait_for_js,
        )

    metrics.batch_total.inc()
    return BatchScrapeResponse(job_id=job_id, status=JobStatus.QUEUED, total_urls=len(urls), invalid_urls=req._invalid_urls)


@router.get(
    "/batch/{job_id}",
    response_model=BatchJobStatus,
    responses=JOB_ID_RESPONSES,
)
async def get_batch_status(
    job_id: str,
    page: int = Query(default=1, ge=1, description="Results page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Results per page"),
):
    """Get the current status and results of a batch scrape job."""
    return await require_job(get_batch_job, job_id, page=page, limit=limit)


@router.delete(
    "/batch/{job_id}",
    responses=JOB_ID_RESPONSES,
)
async def cancel_batch(job_id: str):
    """Cancel a batch scrape. Pages in progress are dropped, finished results are kept."""
    return await cancel("batch", job_id)


@router.post(
    "/batch/extract",
    response_model=BatchExtractResponse,
    status_code=202,
    responses=QUEUE_RESPONSES,
)
async def start_batch_extract(req: BatchExtractRequest):
    """Start an async batch extraction and return its job ID. Poll GET /batch/extract/{job_id} for results."""
    urls = [str(u) for u in req.urls]
    for url in urls:
        note_target(url)
    webhook = str(req.webhook_url) if req.webhook_url else None

    async with queue_errors("batch_extract"):
        job_id = await create_batch_extract_job(urls, req.strategy.value, webhook_url=webhook)
    async with queue_errors("batch_extract", job_id):
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "batch_extract_job",
            job_id,
            orjson.dumps(urls).decode(),
            req.strategy.value,
            req.prompt or "",
            encode(req.schema_hint) or "",
            encode(req.json_schema) or "",
            encode(req.selectors) or "",
            encode(req.xpath_queries) or "",
            orjson.dumps(req.patterns).decode() if isinstance(req.patterns, dict) else (req.patterns or ""),
        )

    metrics.batch_total.inc()
    return BatchExtractResponse(job_id=job_id, status=JobStatus.QUEUED, total_urls=len(urls))


@router.get(
    "/batch/extract/{job_id}",
    response_model=BatchExtractJobStatus,
    responses=JOB_ID_RESPONSES,
)
async def get_batch_extract_status(
    job_id: str,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
):
    """Get batch extraction job status and results."""
    return await require_job(get_batch_extract_job, job_id, page=page, limit=limit)


@router.delete(
    "/batch/extract/{job_id}",
    responses=JOB_ID_RESPONSES,
)
async def cancel_batch_extract(job_id: str):
    """Cancel a batch extraction. Finished results are kept."""
    return await cancel("batch_extract", job_id)
