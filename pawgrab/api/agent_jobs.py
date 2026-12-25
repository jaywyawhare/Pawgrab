from __future__ import annotations

import time
import uuid

from fastapi import APIRouter, Header, Query

from pawgrab.api.agent import check_schema
from pawgrab.api.jobs import cancel, event_stream, paging, queue_errors, require_job
from pawgrab.models.agent import AgentJob, AgentJobList, AgentJobRequest, AgentJobStatus, AgentTrace
from pawgrab.models.common import JOB_ID_RESPONSES, QUEUE_RESPONSES, JobStatus
from pawgrab.queue import agent_jobs
from pawgrab.queue.pool import get_arq_pool

router = APIRouter(prefix="/agent/jobs", tags=["Agent"])


@router.post("", response_model=AgentJob, status_code=202, responses=QUEUE_RESPONSES)
async def start_agent_job(req: AgentJobRequest):
    """Queue a research agent run and return its job ID immediately."""
    await check_schema(req.json_schema)
    async with queue_errors(agent_jobs.PREFIX):
        job_id = await agent_jobs.create_agent_job(req)
    async with queue_errors(agent_jobs.PREFIX, job_id):
        pool = await get_arq_pool()
        await pool.enqueue_job("agent_job", job_id, req.model_dump_json(by_alias=True), _job_id=uuid.uuid4().hex)
    return AgentJob(job_id=job_id, status=JobStatus.QUEUED, prompt=req.prompt[:200], created_at=int(time.time()))


@router.get("", response_model=AgentJobList)
async def list_agent_jobs(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Jobs per page"),
):
    """List agent jobs, newest first."""
    jobs, total = await agent_jobs.list_agent_jobs(page=page, limit=limit)
    return AgentJobList(jobs=jobs, **paging(total, page, limit))


@router.get("/{job_id}", response_model=AgentJobStatus, responses=JOB_ID_RESPONSES)
async def get_agent_job(job_id: str):
    """Get an agent job's status and, once it has ended, its result."""
    return await require_job(agent_jobs.get_agent_job, job_id)


@router.get("/{job_id}/trace", response_model=AgentTrace, responses=JOB_ID_RESPONSES)
async def get_agent_trace(
    job_id: str,
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Steps per page"),
):
    """Get the steps an agent job has taken so far, also while it runs or after it was cancelled."""
    return await require_job(agent_jobs.get_trace, job_id, page=page, limit=limit)


@router.get("/{job_id}/events", responses=JOB_ID_RESPONSES)
async def stream_agent_events(job_id: str, last_event_id: str | None = Header(default=None)):
    """Stream an agent job's steps as Server-Sent Events, from the first one, ending with its outcome.

    Send the Last-Event-ID header to continue after a dropped connection.
    """
    await require_job(agent_jobs.get_trace, job_id, limit=1)
    after = int(last_event_id) if last_event_id and last_event_id.isdecimal() and len(last_event_id) < 10 else 0
    return event_stream(agent_jobs.job_events(job_id, after))


@router.delete("/{job_id}", responses=JOB_ID_RESPONSES)
async def cancel_agent_job(job_id: str):
    """Cancel a queued or running agent job; the steps it took stay readable."""
    return await cancel(agent_jobs.PREFIX, job_id)
