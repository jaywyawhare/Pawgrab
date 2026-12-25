import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.queue import agent_jobs, manager, worker
from pawgrab.queue.manager import _results_key
from tests.test_agent import ScriptedProvider

FINISH = {"action": "finish", "reason": "done", "data": {"price": 10}}


@pytest.fixture
def queue(monkeypatch, fake_redis):
    """Jobs the API put on the queue."""
    queued = []

    async def _enqueue(name, *args, **kw):
        queued.append((name, *args))

    monkeypatch.setattr("pawgrab.api.agent_jobs.get_arq_pool", AsyncMock(return_value=SimpleNamespace(enqueue_job=_enqueue)))
    monkeypatch.setattr(agent_jobs, "_POLL_S", 0.01)
    monkeypatch.setattr("pawgrab.queue.worker._CANCEL_POLL_S", 0.01)
    monkeypatch.setattr("pawgrab.ai.agent._fetch_markdown", AsyncMock(return_value="Plan costs 10 dollars"))
    return queued


def _llm(monkeypatch, decisions):
    monkeypatch.setattr("pawgrab.ai.extractor.get_provider", lambda: ScriptedProvider(decisions))


async def _start(client, queue, **body):
    response = await client.post("/agent/jobs", json={"prompt": "find the price", "urls": ["https://example.com/"], **body})
    assert response.status_code == 202, response.text
    name, *args = queue.pop()
    assert name == "agent_job"
    return response.json()["job_id"], args


def _events(text):
    return [tuple(line.split(": ", 1)[1] for line in block.splitlines() if not line.startswith("id")) for block in text.strip().split("\n\n")]


async def test_job_runs_and_reports_result_trace_and_events(client, queue, monkeypatch):
    _llm(monkeypatch, [FINISH])
    job_id, args = await _start(client, queue, schema={"type": "object", "required": ["price"]})
    waiting = (await client.get(f"/agent/jobs/{job_id}")).json()
    assert waiting["status"] == "queued" and waiting["created_at"] and waiting["result"] is None
    await worker.agent_job({}, *args)
    job = (await client.get(f"/agent/jobs/{job_id}")).json()
    assert job["status"] == "completed" and job["result"]["data"] == {"price": 10} and job["steps_taken"] == 2
    assert job["result"]["field_sources"] == {"price": ["https://example.com/"]}
    trace = (await client.get(f"/agent/jobs/{job_id}/trace", params={"limit": 1})).json()
    assert [s["action"] for s in trace["results"]] == ["fetch"] and trace["has_next"]
    events = _events((await client.get(f"/agent/jobs/{job_id}/events")).text)
    assert [e[0] for e in events] == ["step", "step", "completed"]
    assert json.loads(events[-1][1])["steps"] == 2
    resumed = _events((await client.get(f"/agent/jobs/{job_id}/events", headers={"Last-Event-ID": "1"})).text)
    assert [e[0] for e in resumed] == ["step", "completed"]
    listed = (await client.get("/agent/jobs")).json()
    assert listed["total"] == 1 and listed["jobs"][0]["prompt"] == "find the price"


async def test_cancel_stops_a_running_job_and_keeps_its_steps(client, queue, monkeypatch):
    class Stuck(ScriptedProvider):
        async def extract(self, *args, **kw):
            await asyncio.sleep(30)

    monkeypatch.setattr("pawgrab.ai.extractor.get_provider", lambda: Stuck([]))
    job_id, args = await _start(client, queue)
    running = asyncio.create_task(worker.agent_job({}, *args))
    stream = asyncio.create_task(client.get(f"/agent/jobs/{job_id}/events"))
    while (await client.get(f"/agent/jobs/{job_id}")).json()["steps_taken"] == 0:
        await asyncio.sleep(0.01)
    assert (await client.delete(f"/agent/jobs/{job_id}")).json()["status"] == "cancelling"
    await asyncio.wait_for(running, 5)
    job = (await client.get(f"/agent/jobs/{job_id}")).json()
    assert job["status"] == "cancelled" and job["steps_taken"] == 1
    assert [e[0] for e in _events((await asyncio.wait_for(stream, 5)).text)] == ["step", "cancelled"]
    assert (await client.delete(f"/agent/jobs/{job_id}")).status_code == 404


async def test_failed_run_sends_the_webhook_and_names_the_reason(client, queue, monkeypatch):
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "send_webhook", webhook)
    monkeypatch.setattr(agent_jobs, "run_agent", AsyncMock(side_effect=LLMNotConfiguredError("no key")))
    job_id, args = await _start(client, queue, webhook_url="https://hooks.example.com/x")
    await worker.agent_job({}, *args)
    job = (await client.get(f"/agent/jobs/{job_id}")).json()
    assert job["status"] == "failed" and "PAWGRAB_OPENAI_API_KEY" in job["error"]
    assert webhook.await_args.kwargs["status"] == "failed" and webhook.await_args.args == ("https://hooks.example.com/x",)


async def test_retried_job_does_not_repeat_steps(client, queue, monkeypatch, fake_redis):
    _llm(monkeypatch, [FINISH])
    job_id, args = await _start(client, queue)
    await manager.append_result("agent", job_id, {"action": "fetch", "reason": "from the killed try"})
    await worker.agent_job({"job_try": 2}, *args)
    assert len(fake_redis.data[_results_key("agent", job_id)]) == 2


async def test_queue_down_is_a_503_and_unknown_jobs_a_404(client, fake_redis, monkeypatch):
    monkeypatch.setattr("pawgrab.api.agent_jobs.get_arq_pool", AsyncMock(side_effect=ConnectionError))
    assert (await client.post("/agent/jobs", json={"prompt": "x"})).status_code == 503
    assert (await client.get("/agent/jobs")).json()["jobs"][0]["status"] == "failed"
    for path in ("", "/trace", "/events"):
        assert (await client.get(f"/agent/jobs/aaaaaaaaaaaa{path}")).status_code == 404
        assert (await client.get(f"/agent/jobs/not-an-id{path}")).status_code == 400


@pytest.mark.parametrize("body", [{"only_urls": True}, {"max_tokens": 5}, {"schema": {"description": "x" * 100_001}}, {"max_seconds": 1}])
async def test_bad_limits_are_refused(client, fake_redis, body):
    assert (await client.post("/agent/jobs", json={"prompt": "x", **body})).status_code == 422
