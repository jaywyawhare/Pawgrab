from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import orjson
import structlog
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from redis.exceptions import RedisError

from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import JobStatus
from pawgrab.queue import manager
from pawgrab.queue.pool import JOB_ID_RE

logger = structlog.get_logger()
_MAX_OPTIONS_CHARS = 256_000


def encode(value: dict | list | None) -> str | None:
    """Encode an optional job argument as JSON; empty means None."""
    return orjson.dumps(value).decode() if value else None


def job_fields(request: BaseModel, options: type[BaseModel], events: list | None) -> dict[str, str]:
    """Job fields for the options a caller set and the webhook events they chose.

    @param options type - model whose fields the worker reads
    """
    set_options = request.model_dump_json(include=set(options.model_fields), exclude_unset=True)
    if len(set_options) > _MAX_OPTIONS_CHARS:
        raise PawgrabError(status_code=422, code=ErrorCode.VALIDATION_ERROR, message="scrape_options are too large for a job")
    return {"options": set_options, **({"webhook_events": orjson.dumps(events).decode()} if events else {})}


def _check_job_id(job_id: str) -> None:
    if not JOB_ID_RE.match(job_id):
        raise PawgrabError.invalid_job_id()


def paging(total: int, page: int, limit: int) -> dict:
    """The fields that tell where a page of a list stands."""
    return {"total": total, "page": page, "limit": limit, "has_next": page * limit < total}


def event_stream(events: AsyncIterator[str]) -> StreamingResponse:
    """Send Server-Sent Events that no proxy buffers or caches."""
    return StreamingResponse(events, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def require_job(getter, job_id: str, **page):
    """Load a job, raising a 400 for a malformed ID and a 404 for an unknown one."""
    _check_job_id(job_id)
    job = await getter(job_id, **page)
    if job is None:
        raise PawgrabError.not_found(job_id)
    return job


async def cancel(prefix: str, job_id: str) -> dict:
    """Request cancellation of a job that is still going."""
    _check_job_id(job_id)
    if not await manager.cancel_job(prefix, job_id):
        raise PawgrabError.not_found(job_id)
    return {"job_id": job_id, "status": "cancelling"}


@contextlib.asynccontextmanager
async def queue_errors(prefix: str, job_id: str | None = None):
    """Turn a failure to create or enqueue a job into a 503.

    @param job_id str - job to mark failed, once it has been created
    """
    try:
        yield
    except Exception as exc:
        if job_id is None and not isinstance(exc, (RedisError, OSError)):
            raise
        logger.error(f"{prefix}_{'enqueue' if job_id else 'create'}_failed", error=str(exc))
        if job_id:
            with contextlib.suppress(Exception):
                await manager.update_job(prefix, job_id, status=JobStatus.FAILED, error="Could not be queued")
        raise PawgrabError.queue_unavailable() from exc
