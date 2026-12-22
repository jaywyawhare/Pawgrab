import asyncio
from unittest.mock import AsyncMock, patch

import orjson
import pytest

from pawgrab import main
from pawgrab.engine import storage
from pawgrab.engine.dispatcher import MemoryAdaptiveDispatcher
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.metrics import metrics
from pawgrab.engine.proxy_pool import ProxyPool
from pawgrab.engine.scrape_service import _clean_for_llm, build_response, scrape_url
from pawgrab.models.common import OutputFormat
from pawgrab.queue import manager, worker

_PAGE = "<html><head><title>T</title></head><body><article><p>" + "ordinary words to read here " * 60 + '<a href="/next">more</a></p></article></body></html>'


async def test_worker_starts_due_schedules_on_its_own_queue(monkeypatch):
    run = AsyncMock(return_value=1)
    monkeypatch.setattr("pawgrab.engine.scheduler.run_due_schedules", run)
    pool = object()
    assert await worker.run_schedules({"redis": pool}) == 1
    run.assert_awaited_once_with(pool)


def test_worker_settings_register_the_scheduler():
    from arq.worker import Worker

    built = Worker(functions=worker.WorkerSettings.functions, cron_jobs=worker.WorkerSettings.cron_jobs, handle_signals=False)
    assert "cron:run_schedules" in built.functions


@pytest.mark.parametrize(
    ("raw", "expected"),
    [('{"price":"\\\\d+"}', {"price": "\\d+"}), (r"(?P<n>\d+)", r"(?P<n>\d+)"), ("42", "42"), ("", None)],
)
def test_batch_extract_patterns_are_decoded(raw, expected):
    assert worker._decode_patterns(raw) == expected


async def test_batch_options_reach_the_scraper(fake_redis, client, monkeypatch):
    pool, seen = AsyncMock(), {}

    async def scrape(url, **kwargs):
        seen.update(kwargs)
        return build_response(FetchResult(_PAGE, 200, url), formats=kwargs["formats"], include_metadata=kwargs["include_metadata"])

    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock(return_value=pool)):
        resp = await client.post("/batch/scrape", json={"urls": ["https://a.com/"], "include_metadata": False, "wait_for_js": True})
    assert resp.status_code == 202
    monkeypatch.setattr(worker, "scrape_url", scrape)
    await worker.batch_scrape_job({}, *pool.enqueue_job.await_args.args[1:])
    assert seen["wait_for_js"] is True and seen["include_metadata"] is False
    assert (await manager.get_batch_job(resp.json()["job_id"])).results[0].metadata is None


def test_whole_page_markdown_has_absolute_links():
    resp = build_response(FetchResult(_PAGE, 200, "https://a.com/docs/"), formats=[OutputFormat.MARKDOWN], include_metadata=False, only_main_content=False)
    assert "(https://a.com/next)" in resp.markdown


def test_bm25_without_query_warns():
    resp = build_response(FetchResult(_PAGE, 200, "https://a.com/"), formats=[OutputFormat.MARKDOWN], include_metadata=False, content_filter="bm25")
    assert any("content_filter_query" in w for w in resp.warnings)


@pytest.mark.parametrize("path", ["/scrape", "/parse"])
async def test_invalid_selector_is_rejected(client, path):
    body = {"url": "https://a.com/", "html": "<p>x</p>", "css_selector": "div[["}
    resp = await client.post(path, json=body)
    assert resp.status_code == 422 and "CSS selector" in resp.text


async def test_scrapes_are_counted():
    before = metrics.scrape_total.value, metrics.scrape_success.value, metrics.scrape_failed.value
    with (
        patch("pawgrab.engine.scrape_service.guard_url", AsyncMock()),
        patch("pawgrab.engine.scrape_service.fetch_page", AsyncMock(side_effect=[FetchResult(_PAGE, 200, "https://a.com/"), ConnectionError("down")])),
    ):
        await scrape_url("https://a.com/", cache_ttl=0)
        with pytest.raises(ConnectionError):
            await scrape_url("https://a.com/", cache_ttl=0)
    assert (metrics.scrape_total.value, metrics.scrape_success.value, metrics.scrape_failed.value) == (before[0] + 2, before[1] + 1, before[2] + 1)


def test_llm_cleanup_leaves_code_alone():
    code = "```md\n![alt](x.png)\n\n\n\n<!-- keep -->\n```"
    text = f"![Pic](https://a.com/x_(1).png)\n\n<!-- drop -->\n\n{code}\n\n[Top](#top)\n\nEnd ![b](y.png)"
    out = _clean_for_llm(text)
    assert code in out and out.startswith("Pic\n") and "drop" not in out and "#top" not in out and out.endswith("End b")


async def test_proxy_listing_hides_passwords(client):
    pool = ProxyPool()
    pool.add_proxy("http://user:s3cret@proxy:8080")
    with patch("pawgrab.api.proxy.get_proxy_pool", AsyncMock(return_value=pool)):
        body = orjson.dumps((await client.get("/proxy/pool")).json()).decode()
    assert "s3cret" not in body and "http://user:***@proxy:8080" in body


async def _run_jobs(monkeypatch, ctx, count=6):
    """Run a crawl and a batch of slow pages; returns the most pages scraped at once."""

    running = peak = 0

    async def scrape(url, *, hooks=None, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        result = FetchResult(_PAGE, 200, url)
        if hooks:
            await hooks.fire("after_fetch", url=url, result=result)
        return build_response(result, formats=[OutputFormat.MARKDOWN], include_metadata=False)

    monkeypatch.setattr(worker, "scrape_url", scrape)
    monkeypatch.setattr(worker, "_CRAWL_START_DELAY_S", (0, 0))
    monkeypatch.setattr(worker, "crawl_hints", AsyncMock(return_value=(None, [])))
    urls = [f"https://b.com/{i}" for i in range(count)]
    batch = await manager.create_batch_job(urls, ["markdown"])
    crawl = await manager.create_job("https://a.com/", 2, 1, ["markdown"])
    await asyncio.gather(
        worker.batch_scrape_job(ctx, batch, orjson.dumps(urls).decode(), '["markdown"]'),
        worker.crawl_job(ctx, crawl, "https://a.com/", 2, 1, '["markdown"]'),
    )
    assert (await manager.get_batch_job(batch)).status == "completed" and (await manager.get_job(crawl)).status == "completed"
    return peak


async def test_dispatcher_limits_pages_across_jobs(fake_redis, monkeypatch):
    assert await _run_jobs(monkeypatch, {"dispatcher": MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=2)}) == 2


async def test_batch_concurrency_follows_max_concurrency(fake_redis, monkeypatch):
    monkeypatch.setattr(worker.settings, "max_concurrency", 1)
    monkeypatch.setattr(worker.settings, "worker_max_jobs", 5)
    urls = '["https://b.com/1","https://b.com/2"]'
    active = []

    async def scrape(url, **_):
        import asyncio

        active.append(url)
        assert len(active) == 1
        await asyncio.sleep(0)
        active.remove(url)
        return build_response(FetchResult(_PAGE, 200, url), formats=[OutputFormat.MARKDOWN], include_metadata=False)

    monkeypatch.setattr(worker, "scrape_url", scrape)
    job = await manager.create_batch_job(orjson.loads(urls), ["markdown"])
    await worker.batch_scrape_job({}, job, urls, '["markdown"]')
    assert all(r.success for r in (await manager.get_batch_job(job)).results)


async def test_job_results_are_saved_once_under_their_job(fake_redis, monkeypatch, tmp_path):
    monkeypatch.setattr(storage.settings, "storage_backend", "filesystem")
    monkeypatch.setattr(storage.settings, "storage_path", str(tmp_path))
    monkeypatch.setattr(storage, "_storage", None)
    monkeypatch.setattr("pawgrab.engine.scrape_service.guard_url", AsyncMock())
    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", AsyncMock(side_effect=lambda url, **_: FetchResult(_PAGE, 200, url)))
    monkeypatch.setattr(worker, "_CRAWL_START_DELAY_S", (0, 0))
    monkeypatch.setattr(worker, "crawl_hints", AsyncMock(return_value=(None, [])))
    before = metrics.crawl_pages.value
    crawl = await manager.create_job("https://a.com/", 2, 1, ["markdown"])
    await worker.crawl_job({}, crawl, "https://a.com/", 2, 1, '["markdown"]')
    batch = await manager.create_batch_job(["https://b.com/"], ["markdown"])
    await worker.batch_scrape_job({}, batch, '["https://b.com/"]', '["markdown"]')
    await storage.drain()
    saved = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.json"))
    assert [p.split("_")[0] for p in saved] == [f"batch/{batch}"] + [f"crawl/{crawl}"] * 2
    assert metrics.crawl_pages.value == before + 2


async def test_batch_extraction_is_counted(fake_redis, monkeypatch):
    monkeypatch.setattr(worker, "guard_url", AsyncMock())
    monkeypatch.setattr(worker, "fetch_page", AsyncMock(side_effect=[FetchResult(_PAGE, 200, "https://a.com/"), ConnectionError("down")]))
    before = metrics.extract_total.value, metrics.extract_success.value, metrics.extract_failed.value
    urls = ["https://a.com/", "https://a.com/2"]
    job = await manager.create_batch_extract_job(urls, "css")
    await worker.batch_extract_job({}, job, orjson.dumps(urls).decode(), "css", "", "", "", '{"t":"p"}', "", "")
    assert (metrics.extract_total.value, metrics.extract_success.value, metrics.extract_failed.value) == (before[0] + 2, before[1] + 1, before[2] + 1)


async def test_processes_load_plugins_and_start_their_helpers(monkeypatch):
    load = []
    monkeypatch.setattr("pawgrab.engine.plugins.load_plugins_from_config", lambda: load.append(1))
    async with main.lifespan(main.app):
        assert load == [1]
    ctx = {}
    with patch("pawgrab.engine.proxy_pool.ProxyPool", side_effect=RuntimeError("off")):
        await worker.startup(ctx)
    assert load == [1, 1] and ctx["dispatcher"].current_concurrency == worker.settings.max_concurrency
    await worker.shutdown(ctx)


async def test_selector_that_matches_nothing_is_reported(client):
    resp = build_response(FetchResult(_PAGE, 200, "https://a.com/"), formats=[OutputFormat.MARKDOWN], include_metadata=False, css_selector="#absent")
    assert any("matched nothing" in w for w in resp.warnings)
    parsed = (await client.post("/parse", json={"html": _PAGE, "css_selector": "#absent"})).json()
    assert any("matched nothing" in w for w in parsed["warnings"])
