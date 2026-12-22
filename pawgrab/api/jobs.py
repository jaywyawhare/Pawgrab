from __future__ import annotations

import contextlib

import orjson
import structlog
from redis.exceptions import RedisError

from pawgrab.exceptions import PawgrabError
from pawgrab.models.common import JobStatus
from pawgrab.queue import manager
from pawgrab.queue.pool import JOB_ID_RE

logger = structlog.get_logger()


def encode(value: dict | list | None) -> str | None:
    """Encode an optional job argument as JSON; empty means None."""
    return orjson.dumps(value).decode() if value else None


def _check_job_id(job_id: str) -> None:
    if not JOB_ID_RE.match(job_id):
        raise PawgrabError.invalid_job_id()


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
