from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

import orjson
import structlog

from pawgrab.ai.agent import run_agent
from pawgrab.ai.output import NOT_CONFIGURED, LLMNotConfiguredError
from pawgrab.config import settings
from pawgrab.engine.metrics import metrics
from pawgrab.models.agent import AgentJob, AgentJobRequest, AgentJobStatus, AgentResponse, AgentStep, AgentTrace
from pawgrab.models.common import JobStatus
from pawgrab.queue import manager

logger = structlog.get_logger()

PREFIX = "agent"
_HINT_CHARS = 200
_POLL_S = 1.0
_HEARTBEAT_S = 15.0
_EVENTS_PER_READ = 100


async def create_agent_job(req: AgentJobRequest) -> str:
    """Store a queued agent job.
    @return str - its id
    """
    webhook = str(req.webhook_url) if req.webhook_url else None
    return await manager._create_job(PREFIX, {"prompt": req.prompt[:_HINT_CHARS]}, webhook_url=webhook)


async def _fields(job_id: str) -> dict:
    """Parts of a job that its paginated trace does not carry."""
    redis = await manager.get_redis()
    names = ("prompt", "created_at", "finished_at", "result")
    data = dict(zip(names, await redis.hmget(manager._key(PREFIX, job_id), *names), strict=True))
    finished = data["finished_at"]
    result = AgentResponse(**orjson.loads(data["result"])) if data["result"] else None
    return {"prompt": data["prompt"] or "", "created_at": int(data["created_at"] or 0), "finished_at": int(finished) if finished else None, "result": result}


async def get_trace(job_id: str, *, page: int = 1, limit: int = 50) -> AgentTrace | None:
    """A job's status and one page of its steps."""
    return await manager._load_job(AgentTrace, PREFIX, job_id, page=page, limit=limit)


async def get_agent_job(job_id: str) -> AgentJobStatus | None:
    trace = await get_trace(job_id, limit=1)
    if trace is None:
        return None
    return AgentJobStatus(job_id=job_id, status=trace.status, error=trace.error, steps_taken=trace.total_results or 0, **await _fields(job_id))


async def list_agent_jobs(*, page: int = 1, limit: int = 50) -> tuple[list[AgentJob], int]:
    """List agent jobs, newest first.
    @return tuple - (jobs, total number of jobs)
    """
    redis = await manager.get_redis()
    jobs, total = await manager.list_jobs(PREFIX, page=page, limit=limit)
    found = []
    for job in jobs:
        prompt, finished = await redis.hmget(manager._key(PREFIX, job["job_id"]), "prompt", "finished_at")
        found.append(AgentJob(**job, prompt=prompt or "", finished_at=int(finished) if finished else None))
    return found, total


async def job_events(job_id: str, after: int = 0) -> AsyncIterator[str]:
    """Server-sent events for a job: every stored step after *after*, new ones as they come, then the outcome."""
    redis = await manager.get_redis()
    key = manager._results_key(PREFIX, job_id)
    opened = last_sent = time.monotonic()
    while time.monotonic() - opened < settings.sse_max_duration:
        job = await get_agent_job(job_id)
        steps = await redis.lrange(key, after, after + _EVENTS_PER_READ - 1)
        for step in steps:
            after += 1
            yield f"id: {after}\nevent: step\ndata: {step}\n\n"
        if steps:
            last_sent = time.monotonic()
            continue
        if job is None or job.status in manager.TERMINAL:
            status = job.status.value if job else JobStatus.FAILED.value
            data = {"job_id": job_id, "status": status, "steps": after, "error": job.error if job else "The job expired"}
            yield f"event: {status}\ndata: {orjson.dumps(data).decode()}\n\n"
            return
        if time.monotonic() - last_sent >= _HEARTBEAT_S:
            last_sent = time.monotonic()
            yield ": heartbeat\n\n"
        await asyncio.sleep(_POLL_S)


async def run_agent_job(ctx: dict, job_id: str, request_json: str) -> None:
    """Run a queued agent job, storing each step as it ends, then the result, then send the webhook."""
    from pawgrab.queue.worker import _JobCancelledError, _notifier, _persist, _soft_deadline, _until_cancelled

    req = AgentJobRequest(**orjson.loads(request_json))
    if ctx.get("job_try", 1) > 1:
        await _persist(manager.clear_results, PREFIX, job_id)
    await _persist(manager.update_job, PREFIX, job_id, status=JobStatus.IN_PROGRESS)
    metrics.agent_total.inc()
    steps: asyncio.Queue[AgentStep | None] = asyncio.Queue()
    result: AgentResponse | None = None
    status, error = JobStatus.FAILED, None
    seconds = max(1.0, _soft_deadline() - time.monotonic())

    async def _store_steps() -> None:
        while (step := await steps.get()) is not None:
            await _persist(manager.append_result, PREFIX, job_id, step.model_dump())

    async def _work() -> None:
        nonlocal result
        result = await run_agent(
            **{**req.run_arguments(), "max_seconds": min(req.max_seconds or seconds, seconds)},
            browser_pool=ctx.get("browser_pool"),
            proxy_pool=ctx.get("proxy_pool"),
            on_step=steps.put_nowait,
        )

    writer = asyncio.create_task(_store_steps())
    try:
        await _until_cancelled(PREFIX, job_id, _work())
        status, error = (JobStatus.COMPLETED, None) if result.success else (JobStatus.FAILED, result.error)
    except _JobCancelledError:
        status = JobStatus.CANCELLED
        logger.info("agent_job_cancelled", job_id=job_id)
    except LLMNotConfiguredError:
        error = NOT_CONFIGURED
    except Exception as exc:
        error = f"Agent run failed: {type(exc).__name__}"
        logger.error("agent_job_failed", job_id=job_id, error=str(exc))
    finally:
        steps.put_nowait(None)
        with contextlib.suppress(Exception):
            await writer
    stored = orjson.dumps(result.model_dump(mode="json")).decode() if result else None
    await _persist(manager.update_job, PREFIX, job_id, status=status, error=error, result=stored, finished_at=int(time.time()))
    notifier = await _notifier(PREFIX, job_id)
    await notifier.finish(status.value, pages_scraped=len(result.sources) if result else 0, error=error)
