import asyncio
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from arq.worker import Retry

from pawgrab.config import settings
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.scrape_service import build_response
from pawgrab.queue import manager, records, worker
from tests.test_crawl_job import _fast, _html  # noqa: F401
from tests.test_crawl_options import Hook


class Scraper:
    def __init__(self, slow=()):
        self.calls = {}
        self.fetched = []
        self.slow = slow

    async def __call__(self, url, *, formats, include_metadata, **kwargs):
        self.fetched.append(url)
        self.calls[url] = {"formats": formats, "include_metadata": include_metadata, **kwargs}
        if url in self.slow:
            await asyncio.sleep(30)
        if "bad" in url:
            raise ConnectionError("reset")
        return build_response(FetchResult(_html("Ok"), 200, url), formats=formats, include_metadata=include_metadata)


async def _batch(monkeypatch, urls, scraper=None, *, options=None, ctx=None, job_id=None, **extra):
    scraper = scraper or Scraper()
    monkeypatch.setattr(worker, "scrape_url", scraper)
    webhook = extra.pop("webhook", None)
    fields = {"options": orjson.dumps(options or {}).decode(), **extra}
    job_id = job_id or await manager.create_batch_job(urls, ["markdown"], webhook_url=webhook, extra=fields)
    await worker.batch_scrape_job(ctx or {}, job_id, orjson.dumps(urls).decode(), '["markdown"]', True, False)
    return await manager.get_batch_job(job_id), scraper


async def test_scrape_options_override_the_top_level_ones(fake_redis, monkeypatch):
    options = {"scrape_options": {"formats": ["html"], "include_metadata": False, "cookies": {"a": "b"}, "cache_ttl": 60, "session_id": "s"}}
    job, scraper = await _batch(monkeypatch, ["https://a.com/"], options=options)
    call = scraper.calls["https://a.com/"]
    assert (call["formats"], call["include_metadata"], call["wait_for_js"]) == (["html"], False, False)
    assert (call["cookies"], call["cache_ttl"], call["session_id"]) == ({"a": "b"}, 60, "s")
    assert job.results[0].html and job.results[0].metadata is None


async def test_llm_options_enrich_each_page(fake_redis, monkeypatch):
    with patch("pawgrab.api.scrape.enrich_scrape", AsyncMock(return_value={"summary": "Short."})):
        job, _ = await _batch(monkeypatch, ["https://a.com/", "https://bad.com/"], options={"scrape_options": {"summary": True}})
    assert {r.url: r.summary for r in job.results} == {"https://a.com/": "Short.", "https://bad.com/": None}


async def test_batch_too_long_for_one_run_continues_where_it_stopped(fake_redis, monkeypatch):
    urls = [f"https://a.com/{i}" for i in range(6)]
    ctx = {"redis": fake_redis, "job_id": "run1", "job_try": 1}
    monkeypatch.setattr(settings, "worker_job_timeout", 0.5)
    options = {"max_concurrency": 1}
    first = Scraper(slow={urls[3]})
    with pytest.raises(Retry):
        await _batch(monkeypatch, urls, first, ctx=ctx, options=options)
    job_id = next(iter(fake_redis.data["pawgrab:batch:index"]))
    assert (await manager.get_batch_job(job_id)).urls_scraped == 3
    monkeypatch.setattr(settings, "worker_job_timeout", 600)
    job, second = await _batch(monkeypatch, urls, job_id=job_id, ctx={**ctx, "job_try": 2})
    assert second.fetched == urls[3:]
    assert job.status == "completed" and sorted(r.url for r in job.results) == urls and job.urls_scraped == 6


async def test_batch_ends_when_its_results_fill_the_store(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "max_job_result_bytes", 6_000)
    job, scraper = await _batch(monkeypatch, [f"https://a.com/{i}" for i in range(50)], options={"max_concurrency": 1})
    assert job.status == "failed" and "storage limit" in job.error and 1 < len(scraper.fetched) < 20


async def test_batch_events_and_errors(fake_redis, client, monkeypatch):
    hook = Hook()
    monkeypatch.setattr(worker, "send_webhook", hook)
    job, _ = await _batch(monkeypatch, ["https://a.com/", "https://bad.com/"], webhook="https://hook.test/", webhook_events='["page","completed"]')
    assert [e["event"] for e in hook.sent] == ["page", "page", "completed"] and hook.sent[0]["total_pages"] == 2
    errors = (await client.get(f"/batch/{job.job_id}/errors")).json()
    assert [(e["url"], e["error"], e["code"]) for e in errors["errors"]] == [("https://bad.com/", "reset", "fetch_failed")]
    lines = (await client.get(f"/batch/{job.job_id}/download")).text.splitlines()
    assert {orjson.loads(line)["url"] for line in lines} == {"https://a.com/", "https://bad.com/"}


async def test_invalid_urls_are_set_aside_and_reported(fake_redis, client):
    body = {"urls": ["https://a.com/", "ftp://a.com/x", "nonsense", 7], "ignore_invalid_urls": True}
    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock()) as pool:
        data = (await client.post("/batch/scrape", json=body)).json()
    assert data["total_urls"] == 1 and [bad["url"] for bad in data["invalid_urls"]] == ["ftp://a.com/x", "nonsense", "7"]
    assert pool.return_value.enqueue_job.await_args.args[2] == '["https://a.com/"]'
    assert (await client.get(f"/batch/{data['job_id']}/errors")).json()["total"] == 3
    assert (await client.post("/batch/scrape", json={**body, "ignore_invalid_urls": False})).status_code == 422
    assert (await client.post("/batch/scrape", json={"urls": ["nonsense"], "ignore_invalid_urls": True})).status_code == 422


async def test_rendering_options_contradict_a_batch_without_the_browser(fake_redis, client):
    body = {"urls": ["https://a.com/"], "wait_for_js": False, "scrape_options": {"mobile": True}}
    refused = await client.post("/batch/scrape", json=body)
    assert refused.status_code == 422 and "'mobile' in scrape_options needs the browser" in refused.text
    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock()):
        assert (await client.post("/batch/scrape", json={**body, "scrape_options": {"mobile": True, "wait_for_js": True}})).status_code == 202


async def test_repeated_submission_with_a_key_starts_one_batch(fake_redis, client):
    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock()) as pool:
        sent = [await client.post("/batch/scrape", json={"urls": ["https://a.com/"]}, headers={"Idempotency-Key": "k1"}) for _ in range(2)]
        clash = await client.post("/batch/scrape", json={"urls": ["https://b.com/"]}, headers={"Idempotency-Key": "k1"})
    assert sent[0].json() == sent[1].json() and pool.return_value.enqueue_job.await_count == 1
    assert clash.status_code == 422


async def test_status_does_not_load_the_url_list(fake_redis):
    job_id = await manager.create_batch_job([f"https://a.com/{i}" for i in range(1000)], ["markdown"])
    assert len(str(fake_redis.data[f"pawgrab:batch:{job_id}"])) < 1_000


async def test_retry_keeps_the_invalid_urls_reported_at_submission(fake_redis, monkeypatch):
    job_id = await manager.create_batch_job(["https://a.com/"], ["markdown"], extra={"options": "{}"})
    await records.append_errors("batch", job_id, records.error_entry("nope", ValueError("bad")))
    job, _ = await _batch(monkeypatch, ["https://a.com/"], job_id=job_id, ctx={"job_try": 2})
    assert (job.error_count, job.total_results) == (1, 1)


@pytest.mark.parametrize("flag", [True, "true", 1])
async def test_ignore_invalid_urls_accepts_every_spelling_of_true(fake_redis, client, flag):
    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock()):
        response = await client.post("/batch/scrape", json={"urls": ["https://a.com", "nope", 5, None], "ignore_invalid_urls": flag})
    assert response.status_code == 202
    assert [bad["url"] for bad in response.json()["invalid_urls"]] == ["nope", "5", "None"]


@pytest.mark.parametrize("profile", [None, "site"])
async def test_pages_read_with_a_profile_are_not_copied_to_storage(fake_redis, monkeypatch, profile):
    saved = []
    monkeypatch.setattr(worker, "save_later", lambda prefix, url, *args, **options: saved.append(url))
    await _batch(monkeypatch, ["https://a.com/"], options={"scrape_options": {"profile": profile}})
    assert saved == ([] if profile else ["https://a.com/"])
