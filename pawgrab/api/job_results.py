from __future__ import annotations

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from pawgrab.api.jobs import paging, require_job
from pawgrab.models.common import JOB_ID_RESPONSES, JobErrorsResponse
from pawgrab.queue.manager import get_batch_extract_job, get_batch_job, get_job
from pawgrab.queue.records import iter_results, list_errors

router = APIRouter()
_GETTERS = {"crawl": get_job, "batch": get_batch_job, "batch_extract": get_batch_extract_job}


async def _errors(prefix: str, job_id: str, page: int, limit: int) -> JobErrorsResponse:
    job = await require_job(_GETTERS[prefix], job_id, limit=1)
    errors, total = await list_errors(prefix, job_id, page=page, limit=limit)
    return JobErrorsResponse(job_id=job_id, status=job.status, errors=errors, **paging(total, page, limit))


async def _download(prefix: str, job_id: str) -> StreamingResponse:
    job = await require_job(_GETTERS[prefix], job_id, limit=1)
    headers = {"Content-Disposition": f'attachment; filename="{prefix}-{job_id}.ndjson"', "X-Total-Results": str(job.total_results), "X-Job-Status": job.status.value}
    return StreamingResponse(iter_results(prefix, job_id), media_type="application/x-ndjson", headers=headers)


_PAGE = Query(default=1, ge=1, description="Page number")
_LIMIT = Query(default=100, ge=1, le=500, description="Errors per page")
_NDJSON = {**JOB_ID_RESPONSES, 200: {"content": {"application/x-ndjson": {}}, "description": "One result per line"}}


@router.get("/crawl/{job_id}/errors", tags=["Crawl"], response_model=JobErrorsResponse, responses=JOB_ID_RESPONSES)
async def get_crawl_errors(job_id: str, page: int = _PAGE, limit: int = _LIMIT):
    """List the pages of a crawl that failed or were refused, robots.txt blocks included."""
    return await _errors("crawl", job_id, page, limit)


@router.get("/crawl/{job_id}/download", tags=["Crawl"], response_class=StreamingResponse, responses=_NDJSON)
async def download_crawl(job_id: str):
    """Download every result stored so far as NDJSON, one page per line."""
    return await _download("crawl", job_id)


@router.get("/batch/extract/{job_id}/errors", tags=["Batch"], response_model=JobErrorsResponse, responses=JOB_ID_RESPONSES)
async def get_batch_extract_errors(job_id: str, page: int = _PAGE, limit: int = _LIMIT):
    """List the URLs of a batch extraction that failed."""
    return await _errors("batch_extract", job_id, page, limit)


@router.get("/batch/extract/{job_id}/download", tags=["Batch"], response_class=StreamingResponse, responses=_NDJSON)
async def download_batch_extract(job_id: str):
    """Download every result stored so far as NDJSON, one URL per line."""
    return await _download("batch_extract", job_id)


@router.get("/batch/{job_id}/errors", tags=["Batch"], response_model=JobErrorsResponse, responses=JOB_ID_RESPONSES)
async def get_batch_errors(job_id: str, page: int = _PAGE, limit: int = _LIMIT):
    """List the URLs of a batch that failed, including the ones skipped by ignore_invalid_urls."""
    return await _errors("batch", job_id, page, limit)


@router.get("/batch/{job_id}/download", tags=["Batch"], response_class=StreamingResponse, responses=_NDJSON)
async def download_batch(job_id: str):
    """Download every result stored so far as NDJSON, one URL per line."""
    return await _download("batch", job_id)
