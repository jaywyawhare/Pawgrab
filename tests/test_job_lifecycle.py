import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.scrape_service import build_response
from pawgrab.models.common import OutputFormat
from pawgrab.queue import manager, worker
from pawgrab.queue.manager import cancel_job, get_dead_letters, is_cancel_requested, list_jobs, record_dead_letter


async def test_cancel_crawl_flags_job(fake_redis):
    fake_redis.data["pawgrab:crawl:abc123def456"] = {"status": "in_progress"}
    assert await cancel_job("crawl", "abc123def456") is True
    assert await is_cancel_requested("crawl", "abc123def456") is True


async def test_cancel_missing_job_returns_false(fake_redis):
    assert await cancel_job("crawl", "aaaaaaaaaaaa") is False


async def test_cancel_completed_job_returns_false(fake_redis):
    fake_redis.data["pawgrab:crawl:dddddddddddd"] = {"status": "completed"}
    assert await cancel_job("crawl", "dddddddddddd") is False


async def test_list_crawl_jobs(fake_redis):
    fake_redis.data["pawgrab:crawl:index"] = {"1111aaaaaaaa": 100, "2222bbbbbbbb": 200}
    fake_redis.data["pawgrab:crawl:1111aaaaaaaa"] = {"status": "completed", "created_at": "100"}
    fake_redis.data["pawgrab:crawl:2222bbbbbbbb"] = {"status": "in_progress", "created_at": "200"}
    jobs, total = await list_jobs("crawl")
    assert total == 2
    assert jobs[0]["job_id"] == "2222bbbbbbbb"


async def test_dead_letter_roundtrip(fake_redis):
    await record_dead_letter("crawl", "faaaaaaaaa11", "boom", meta={"url": "https://x"})
    entries = await get_dead_letters()
    assert len(entries) == 1
    assert entries[0]["job_id"] == "faaaaaaaaa11"
    assert entries[0]["error"] == "boom"


async def test_cancel_endpoint(fake_redis, client):
    fake_redis.data["pawgrab:crawl:eeee11112222"] = {"status": "in_progress"}
    resp = await client.delete("/crawl/eeee11112222")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelling"


_ARQ = {"job_id": "run1", "job_try": 1}


async def _started(prefix="crawl", job_try=1):
    job_id = await (manager.create_job("https://a.com/", 5, 1, ["markdown"]) if prefix == "crawl" else manager.create_batch_job(["https://a.com/"], ["markdown"]))
    assert await manager.begin_run(prefix, job_id, "run1", job_try)
    await manager.update_job(prefix, job_id, status="in_progress")
    return job_id


async def test_job_of_a_killed_worker_is_reported_failed(fake_redis):
    job_id = await _started(job_try=manager.MAX_TRIES)
    assert (await manager.get_job(job_id)).status == "in_progress"
    await fake_redis.delete(manager._alive_key("crawl", job_id))
    job = await manager.get_job(job_id)
    assert job.status == "failed" and "worker" in job.error.lower()
    assert (await manager.list_jobs("crawl"))[0][0]["status"] == "failed"
    assert await manager.cancel_job("crawl", job_id) is False


async def test_job_that_arq_will_retry_is_still_running(fake_redis):
    job_id = await _started()
    await fake_redis.delete(manager._alive_key("crawl", job_id))
    fake_redis.data["arq:job:run1"] = "queued again"
    assert (await manager.get_job(job_id)).status == "in_progress"
    del fake_redis.data["arq:job:run1"]
    assert (await manager.get_job(job_id)).status == "failed"


async def test_job_finishing_during_the_check_is_not_called_dead(fake_redis, monkeypatch):
    job_id = await _started()
    stale = await fake_redis.hgetall(manager._key("crawl", job_id))
    await manager.update_job("crawl", job_id, status=manager.CrawlStatus.COMPLETED)
    await manager.end_run("crawl", job_id, finished=True)
    assert await manager._is_dead("crawl", job_id, stale) is False


async def test_worker_marks_dead_jobs_failed_and_notifies(fake_redis, monkeypatch):
    hook = AsyncMock()
    monkeypatch.setattr(worker, "send_webhook", hook)
    job_id = await _started("batch", job_try=manager.MAX_TRIES)
    await manager.update_job("batch", job_id, webhook_url="https://hook.test/")
    assert await worker.reap_dead_jobs({}) == 0
    await fake_redis.delete(manager._alive_key("batch", job_id))
    assert await worker.reap_dead_jobs({}) == 1
    assert fake_redis.data[manager._key("batch", job_id)]["status"] == "failed"
    assert hook.await_args.kwargs["status"] == "failed" and hook.await_args.kwargs["job_type"] == "batch"
    assert (await manager.get_dead_letters())[0]["job_id"] == job_id
    assert await worker.reap_dead_jobs({}) == 0 and hook.await_count == 1


async def test_crawl_of_a_dead_worker_can_be_resumed_and_the_old_run_gives_way(fake_redis, client):
    pool = AsyncMock()
    job_id = await _started()
    fake_redis.data["arq:job:run1"] = "queued again"
    body = {"url": "https://a.com/", "resume_job_id": job_id}
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock(return_value=pool)):
        assert (await client.post("/crawl", json=body)).status_code == 409
        await fake_redis.delete(manager._alive_key("crawl", job_id))
        assert (await client.post("/crawl", json=body)).status_code == 202
    with patch("pawgrab.queue.worker.scrape_url", AsyncMock()) as scrape:
        await worker.crawl_job({"job_id": "run1", "job_try": 2}, job_id, "https://a.com/", 5, 1, '["markdown"]')
    scrape.assert_not_awaited()
    new_run = pool.enqueue_job.await_args.kwargs["_job_id"]
    assert await manager.begin_run("crawl", job_id, new_run, 1)


async def test_expired_job_is_not_run(fake_redis):
    with patch("pawgrab.queue.worker.scrape_url", AsyncMock()) as scrape:
        await worker.batch_scrape_job(_ARQ, "abcdefabcdef", '["https://a.com/"]', '["markdown"]')
    scrape.assert_not_awaited()
    assert not any("abcdefabcdef" in key for key in fake_redis.data)


async def test_results_after_the_checkpoint_are_dropped_on_resume(fake_redis):
    """The resumed run fetches those pages again, so keeping them would list them twice."""

    job_id = await manager.create_job("https://a.com/", 5, 1, ["markdown"])
    for i in range(3):
        await manager.append_result("crawl", job_id, {"success": True, "url": f"https://a.com/{i}"})
        if i == 1:
            await manager.save_checkpoint(job_id, visited={"x"}, queue=[], pages_scraped=2, cookie_jar={})
    assert (await manager.load_checkpoint(job_id))["pages_scraped"] == 2
    assert (await manager.get_job(job_id)).total_results == 2


async def _run_batch(client, monkeypatch, kind, scrape, during):
    hook = AsyncMock()
    monkeypatch.setattr(worker, "send_webhook", hook)
    monkeypatch.setattr(worker, "_CANCEL_POLL_S", 0.01)
    urls = [f"https://a.com/{i}" for i in range(5)]
    raw = json.dumps(urls)
    if kind == "batch":
        job_id = await manager.create_batch_job(urls, ["markdown"], webhook_url="https://hook.test/")
        monkeypatch.setattr(worker, "scrape_url", scrape)
        run = worker.batch_scrape_job({}, job_id, raw, '["markdown"]')
    else:
        job_id = await manager.create_batch_extract_job(urls, "css", webhook_url="https://hook.test/")
        monkeypatch.setattr(worker, "guard_url", AsyncMock())
        monkeypatch.setattr(worker, "fetch_page", scrape)
        run = worker.batch_extract_job({}, job_id, raw, "css", "", "", "", '{"t":"h1"}', "", "")
    task = asyncio.create_task(run)
    await during()
    path = "/batch/extract" if kind == "batch_extract" else "/batch"
    resp = await client.delete(f"{path}/{job_id}")
    assert resp.status_code == 200 and resp.json() == {"job_id": job_id, "status": "cancelling"}
    await asyncio.wait_for(task, 5)
    assert (await client.delete(f"{path}/{job_id}")).status_code == 404
    return (await client.get(f"{path}/{job_id}")).json(), hook


@pytest.mark.parametrize("kind", ["batch", "batch_extract"])
async def test_batch_can_be_cancelled_while_a_page_hangs(fake_redis, client, monkeypatch, kind):
    hanging = asyncio.Event()

    async def scrape(url, **_):
        if not url.endswith("/0"):
            hanging.set()
            await asyncio.sleep(60)
        page = FetchResult("<h1>Hi</h1><p>text</p>", 200, url)
        return page if kind == "batch_extract" else build_response(page, formats=[OutputFormat.MARKDOWN], include_metadata=False)

    job, hook = await _run_batch(client, monkeypatch, kind, scrape, hanging.wait)
    assert job["status"] == "cancelled" and [r["url"] for r in job["results"]] == ["https://a.com/0"]
    assert hook.await_args.kwargs["status"] == "cancelled" and hook.await_args.kwargs["pages_scraped"] == 1


async def test_batch_cancelled_in_the_queue_never_starts(fake_redis, monkeypatch):
    scrape = AsyncMock()
    monkeypatch.setattr(worker, "scrape_url", scrape)
    job_id = await manager.create_batch_job(["https://a.com/"], ["markdown"])
    assert await manager.cancel_job("batch", job_id)
    await worker.batch_scrape_job({}, job_id, '["https://a.com/"]', '["markdown"]')
    scrape.assert_not_awaited()
    assert (await manager.get_batch_job(job_id)).status == "cancelled"


async def test_batch_cancel_validates_the_id(fake_redis, client):
    assert (await client.delete("/batch/nope")).status_code == 400
    assert (await client.delete("/batch/abcdefabcdef")).status_code == 404
