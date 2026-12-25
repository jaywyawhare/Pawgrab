import asyncio
import time
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from arq.worker import Retry

from pawgrab.config import settings
from pawgrab.engine.crawl_scope import dedupe_key
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.url_filter import PathFilter, SlowPatternError
from pawgrab.models.crawl import CrawlRequest, CrawlSettings
from pawgrab.models.scrape import ScrapeOptions
from pawgrab.queue import manager, records, worker
from pawgrab.utils.url_safety import SSRFError
from tests.test_crawl_job import Site, _crawl, _fast, _html  # noqa: F401


class RecordingSite(Site):
    def __init__(self, pages):
        super().__init__(pages)
        self.calls = {}

    async def scrape(self, url, *, formats, hooks, **kwargs):
        self.calls[url] = {"formats": formats, **kwargs}
        return await super().scrape(url, formats=formats, hooks=hooks, **kwargs)


async def _job(options=None, events=None, webhook=None, max_pages=10):
    extra = {"options": orjson.dumps(options or {}).decode()}
    if events:
        extra["webhook_events"] = orjson.dumps(events).decode()
    return await manager.create_job("https://a.com/", max_pages, 3, ["markdown"], webhook_url=webhook, extra=extra)


def _linked(count, **pages):
    links = [f"/p{i}" for i in range(count)]
    return {"https://a.com/": _html("Home", links), **{f"https://a.com{path}": _html(f"Page {path}") for path in links}, **pages}


def _sitemap(monkeypatch, *urls):
    async def discover(url, *, limit, sitemap, accept):
        assert sitemap == "only"
        return [u for u in urls if accept(u)][:limit], "sitemap"

    monkeypatch.setattr("pawgrab.engine.sitemap.discover_urls", discover)


def test_every_scrape_option_reaches_the_scraper():
    import inspect

    arguments = ScrapeOptions(links=True, mobile=True, document={"pages": "1-2"}).scrape_arguments()
    assert set(arguments) <= set(inspect.signature(scrape_url).parameters)
    assert arguments["render"].mobile and arguments["outputs"].links and arguments["document"]["pages"] == "1-2"


@pytest.mark.parametrize("top_level", [True, False])
async def test_crawl_uses_a_profile_named_in_either_place(fake_redis, monkeypatch, top_level):
    job_id = await _job({"scrape_options": {} if top_level else {"profile": "site"}})
    job, site = await _crawl(monkeypatch, RecordingSite(_linked(1)), job_id=job_id, **({"profile": "site"} if top_level else {}))
    assert job.pages_scraped == 2
    assert all(call["profile"] == "site" and not call["anonymous_cookies"] for call in site.calls.values())


async def test_scrape_options_apply_to_every_page(fake_redis, monkeypatch):
    options = {"formats": ["text"], "css_selector": "main", "actions": [{"type": "scroll", "direction": "down"}], "timeout": 5000}
    job_id = await _job({"scrape_options": options})
    job, site = await _crawl(monkeypatch, RecordingSite(_linked(1)), job_id=job_id, ctx={"browser_pool": object()})
    assert job.pages_scraped == 2
    for call in site.calls.values():
        assert (call["formats"], call["css_selector"], call["timeout"], call["cache_ttl"]) == (["text"], "main", 5000, 0)
        assert call["actions"][0].amount == 500
    assert job.results[0].text and job.results[0].markdown is None


@pytest.mark.parametrize("options, followed", [({}, set()), ({"document": {}}, {"/a.pdf", "/b.DOCX"})])
async def test_files_are_followed_when_document_options_are_set(fake_redis, monkeypatch, options, followed):
    links = ["/page", "/a.pdf", "/b.DOCX", "/c.jpg", "/d.zip"]
    pages = {"https://a.com/": _html("Home", links), **{f"https://a.com{path}": _html(f"Page {path}") for path in links}}
    _, site = await _crawl(monkeypatch, RecordingSite(pages), job_id=await _job({"scrape_options": options}))
    assert set(site.calls) == {f"https://a.com{path}" for path in {"/", "/page"} | followed}


async def test_caller_credentials_stay_on_the_start_host(fake_redis, monkeypatch):
    pages = {
        "https://a.com/": _html("Home", ["/in", "https://docs.a.com/d", "https://b.com/x"]),
        "https://a.com/in": _html("Inner"),
        "https://docs.a.com/d": _html("Docs"),
        "https://b.com/x": _html("Other"),
    }
    job_id = await _job({"scrape_options": {"cookies": {"sid": "s"}, "headers": {"Authorization": "Bearer t", "Accept-Language": "de"}, "session_id": "abc"}})
    _, site = await _crawl(monkeypatch, RecordingSite(pages), job_id=job_id, allowed_domains='["a.com","docs.a.com","b.com"]')
    assert site.calls["https://a.com/in"]["cookies"] == {"sid": "s"} and "Authorization" in site.calls["https://a.com/in"]["headers"]
    for url in ("https://docs.a.com/d", "https://b.com/x"):
        call = site.calls[url]
        assert (call["cookies"], call["headers"], call["session_id"]) == (None, {"Accept-Language": "de"}, None)
    assert all(call["anonymous_cookies"] is False for call in site.calls.values())


async def test_screenshots_without_a_browser_fail_with_the_reason(fake_redis, monkeypatch):
    job_id = await _job({"scrape_options": {"screenshot": True}})
    job, _ = await _crawl(monkeypatch, _linked(0), job_id=job_id)
    assert job.status == "failed" and "Browser pool unavailable" in job.error


async def test_query_variants_are_crawled_once(fake_redis, monkeypatch):
    links = ["/list?page=1", "/list?page=2", "/list", "/other?x=1"]
    pages = {"https://a.com/": _html("Home", links), **{f"https://a.com{link}": _html(f"Page {link}") for link in links}}
    job, _ = await _crawl(monkeypatch, dict(pages), job_id=await _job())
    assert job.pages_scraped == 5
    job, _ = await _crawl(monkeypatch, dict(pages), job_id=await _job({"ignore_query_parameters": True}))
    assert job.pages_scraped == 3


def test_similar_urls_share_a_key():
    same = ["https://a.com/Docs/index.html", "http://www.a.com/docs/", "https://a.com//docs?PHPSESSID=1", "https://a.com/docs/;jsessionid=9A", "https://a.com/%64ocs"]
    assert len({dedupe_key(url, similar=True) for url in same}) == 1
    assert len({dedupe_key(url) for url in same}) == 4
    assert dedupe_key("https://a.com/docs?id=1", similar=True) != dedupe_key("https://a.com/docs?id=2", similar=True)


async def test_sitemap_modes(fake_redis, monkeypatch):
    pages = {"https://a.com/": _html("Home", ["/linked"]), "https://a.com/linked": _html("Linked"), "https://a.com/mapped": _html("Mapped", ["/deeper"])}
    pages["https://a.com/deeper"] = _html("Deeper")
    _sitemap(monkeypatch, "https://a.com/mapped", "https://a.com/skipped/x", "https://b.com/y")
    found = {}
    for mode in ("include", "only", "skip"):
        job, _ = await _crawl(monkeypatch, dict(pages), job_id=await _job({"sitemap": mode}), exclude_path_patterns='["^/skipped"]')
        found[mode] = {r.url.removeprefix("https://a.com") for r in job.results}
    assert found == {"include": {"/", "/linked", "/mapped", "/deeper"}, "only": {"/mapped"}, "skip": {"/", "/linked"}}


async def test_only_mode_without_a_sitemap_fails(fake_redis, monkeypatch):
    _sitemap(monkeypatch)
    job, site = await _crawl(monkeypatch, _linked(1), job_id=await _job({"sitemap": "only"}))
    assert job.status == "failed" and "no sitemap" in job.error and site.fetched == []


async def test_pace_follows_the_caller_but_never_undercuts_robots(monkeypatch):
    assert await worker._crawl_pace("https://a.com/", None, 2.0) == (1, (2.0, 2.0))
    assert await worker._crawl_pace("https://a.com/", 4, 2.0) == (4, (2.0, 2.0))
    assert (await worker._crawl_pace("https://a.com/", 100))[0] == settings.max_concurrency
    monkeypatch.setattr(worker, "crawl_hints", AsyncMock(return_value=(7.0, [])))
    assert await worker._crawl_pace("https://a.com/", 8, 1.0) == (1, (7.0, 7.0))


async def test_crawl_concurrency_is_bounded(fake_redis, monkeypatch):
    running = peak = 0

    class Slow(Site):
        async def scrape(self, url, **kwargs):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return await super().scrape(url, **kwargs)

    await _crawl(monkeypatch, Slow(_linked(9)), job_id=await _job({"max_concurrency": 2}))
    assert peak == 2


async def test_max_duration_ends_with_partial_results_that_can_be_resumed(fake_redis, monkeypatch):
    class Slow(Site):
        async def scrape(self, url, **kwargs):
            await asyncio.sleep(0 if url == "https://a.com/" else 30)
            return await super().scrape(url, **kwargs)

    job_id = await _job({"max_duration": 10})
    fake_redis.data[f"pawgrab:crawl:{job_id}"]["started_at"] = str(time.time() - 9.5)
    job, _ = await asyncio.wait_for(_crawl(monkeypatch, Slow(_linked(3)), job_id=job_id), 5)
    assert (job.status, job.stop_reason, job.pages_scraped) == ("completed", "max_duration", 1)
    await manager.prepare_resume(job_id, "run2")
    job, site = await _crawl(monkeypatch, _linked(3), job_id=job_id, resume=True)
    assert (job.status, job.stop_reason, job.pages_scraped) == ("completed", None, 4)
    assert "https://a.com/" not in site.fetched


async def test_page_limit_is_reported_and_can_be_raised(fake_redis, monkeypatch):
    job_id = await _job(max_pages=2)
    job, _ = await _crawl(monkeypatch, _linked(4), job_id=job_id, max_pages=2)
    assert (job.stop_reason, job.pages_scraped) == ("max_pages", 2)
    job, _ = await _crawl(monkeypatch, _linked(4), job_id=job_id, max_pages=9, resume=True)
    assert job.pages_scraped == 5 and len({r.url for r in job.results}) == 5


async def test_result_storage_is_bounded(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "max_job_result_bytes", 6_000)
    job, _ = await _crawl(monkeypatch, _linked(30), job_id=await _job({"max_concurrency": 1}, max_pages=50), max_pages=50)
    stored = int(fake_redis.data[f"pawgrab:crawl:{job.job_id}"]["result_bytes"])
    assert job.stop_reason == "result_size" and 6_000 < stored < 12_000


async def test_queue_is_bounded_and_dropped_links_stay_discoverable():
    html = _html("Home", [f"/p{i}" for i in range(50)])
    chain = worker._build_filter_chain()
    first = worker._extract_links(html, "https://a.com/", "https://a.com/", set(), chain, limit=10)
    second = worker._extract_links(html, "https://a.com/", "https://a.com/", set(), chain)
    assert len(first) == 10 and len(second) == 40


async def test_long_crawl_that_progresses_does_not_use_up_its_tries(fake_redis, monkeypatch):
    ctx = {"redis": fake_redis, "job_id": "run1", "job_try": worker.MAX_TRIES}
    job_id = await _job()
    checks = iter([time.monotonic() + 60])
    monkeypatch.setattr(worker, "_soft_deadline", lambda: next(checks) - 59.8)

    class Slow(Site):
        async def scrape(self, url, **kwargs):
            await asyncio.sleep(0 if url == "https://a.com/" else 0.5)
            return await super().scrape(url, **kwargs)

    with pytest.raises(Retry):
        await _crawl(monkeypatch, Slow(_linked(3)), job_id=job_id, ctx=ctx)
    assert fake_redis.data["arq:retry:run1"] == 1
    assert fake_redis.data[f"pawgrab:crawl:{job_id}"]["run_try"] == "1"
    fake_redis.data["arq:job:run1"] = "queued"
    assert (await manager.get_job(job_id)).status == "in_progress"


async def test_continued_crawl_keeps_the_host_its_start_page_moved_to(fake_redis, monkeypatch):
    pages = {"https://a.com/": (_html("Home", ["https://new.com/x"]), "https://new.com/"), "https://new.com/x": _html("X")}
    job_id = await _job(max_pages=1)
    await _crawl(monkeypatch, pages, job_id=job_id, max_pages=1)
    job, _ = await _crawl(monkeypatch, pages, job_id=job_id, max_pages=5, resume=True)
    assert job.pages_scraped == 2


async def test_errors_are_listed_apart_from_results(fake_redis, client, monkeypatch):
    pages = _linked(1, **{"https://a.com/": _html("Home", ["/robots", "/private", "/slow", "/gone", "/p0"])})
    pages |= {
        "https://a.com/robots": PermissionError("URL blocked by robots.txt: https://a.com/robots"),
        "https://a.com/private": SSRFError("private"),
        "https://a.com/slow": TimeoutError("Request timed out after 30000ms"),
    }
    job, _ = await _crawl(monkeypatch, pages, job_id=await _job())
    body = (await client.get(f"/crawl/{job.job_id}/errors?limit=2")).json()
    assert (body["status"], body["total"], body["has_next"], job.error_count) == ("completed", 3, True, 3)
    rest = (await client.get(f"/crawl/{job.job_id}/errors?limit=2&page=2")).json()
    codes = {e["url"].rsplit("/", 1)[1]: e["code"] for e in body["errors"] + rest["errors"]}
    assert codes["robots"] == "robots_blocked" and codes["private"] == "validation_error" and codes["slow"] == "timeout"


async def test_error_list_is_capped(fake_redis, monkeypatch):
    monkeypatch.setattr(records, "MAX_ERRORS", 3)
    job_id = await _job()
    for i in range(5):
        await records.append_errors("crawl", job_id, records.error_entry(f"https://a.com/{i}", "x" * 9_000))
    errors, total = await records.list_errors("crawl", job_id, page=1, limit=10)
    assert total == 3 and errors[0].url == "https://a.com/0" and len(errors[0].error) == 500


async def test_ndjson_download_has_every_result(fake_redis, client, monkeypatch):
    job, _ = await _crawl(monkeypatch, _linked(24), job_id=await _job(max_pages=100), max_pages=100)
    resp = await client.get(f"/crawl/{job.job_id}/download")
    rows = [orjson.loads(line) for line in resp.text.splitlines()]
    assert resp.headers["content-type"].startswith("application/x-ndjson") and resp.headers["x-total-results"] == "25"
    assert len({row["url"] for row in rows}) == 25 and all(row["markdown"] for row in rows)
    assert (await client.get("/crawl/" + "f" * 12 + "/download")).status_code == 404
    assert (await client.get("/crawl/nope/errors")).status_code == 400


async def test_active_crawls(fake_redis, client):
    queued, running, ended = await _job(), await _job(), await _job()
    await manager.create_batch_job(["https://a.com/"], ["markdown"])
    assert await manager.begin_run("crawl", running, "run1", 1)
    await manager.update_job("crawl", running, status="in_progress")
    await manager.update_job("crawl", ended, status="completed")
    body = (await client.get("/crawl/active")).json()
    assert {(c["job_id"], c["status"]) for c in body["crawls"]} == {(queued, "queued"), (running, "in_progress")} and body["total"] == 2
    assert "options" not in body["crawls"][0]


class Hook:
    def __init__(self, ok=True):
        self.sent = []
        self.ok = ok

    async def __call__(self, url, **payload):
        self.sent.append(payload)
        return self.ok


async def test_chosen_webhook_events_arrive_in_order(fake_redis, monkeypatch):
    hook = Hook()
    monkeypatch.setattr(worker, "send_webhook", hook)
    job_id = await _job(events=["started", "page", "completed"], webhook="https://hook.test/")
    await _crawl(monkeypatch, _linked(2, **{"https://a.com/p1": ConnectionError("reset")}), job_id=job_id)
    assert [e["event"] for e in hook.sent] == ["started", "page", "page", "page", "completed"]
    assert sorted(e["data"]["success"] for e in hook.sent[1:4]) == [False, True, True]
    assert hook.sent[-1]["pages_scraped"] == 2


async def test_only_chosen_final_events_are_sent(fake_redis, monkeypatch):
    for events, expected in ((["failed"], []), (["completed"], ["completed"]), (None, [None])):
        hook = Hook()
        monkeypatch.setattr(worker, "send_webhook", hook)
        await _crawl(monkeypatch, _linked(1), job_id=await _job(events=events, webhook="https://hook.test/"))
        assert [e.get("event") for e in hook.sent] == expected


async def test_dead_receiver_does_not_hold_the_crawl(fake_redis, monkeypatch):
    hook = Hook(ok=False)
    monkeypatch.setattr(worker, "send_webhook", hook)
    job_id = await _job(events=["page"], webhook="https://hook.test/", max_pages=40)
    job, _ = await asyncio.wait_for(_crawl(monkeypatch, _linked(30), job_id=job_id, max_pages=40), 10)
    assert job.pages_scraped == 31 and len(hook.sent) == 3


async def test_options_travel_with_the_job_and_survive_a_resume(fake_redis, client):
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock()) as pool:
        body = {"url": "https://a.com", "scrape_options": {"headers": {"Authorization": "Bearer t0ken"}}, "sitemap": "skip", "delay": 1}
        job_id = (await client.post("/crawl", json=body)).json()["job_id"]
        assert "t0ken" not in str(pool.return_value.enqueue_job.await_args)
        await manager.update_job("crawl", job_id, status="cancelled")
        resp = await client.post("/crawl", json={"url": "https://a.com", "resume_job_id": job_id, "delay": 3, "max_pages": 700})
    assert resp.status_code == 202
    stored = fake_redis.data[f"pawgrab:crawl:{job_id}"]
    options = orjson.loads(stored["options"])
    assert options["delay"] == 3 and options["sitemap"] == "skip" and options["scrape_options"]["headers"] and stored["max_pages"] == "700"
    assert "t0ken" not in (await client.get(f"/crawl/{job_id}")).text


@pytest.mark.parametrize(
    "bad",
    [
        {"max_pages": 10_001},
        {"max_duration": 1},
        {"max_concurrency": 0},
        {"webhook_events": ["finished"]},
        {"sitemap": "maybe"},
        {"scrape_options": {"css_selector": "div["}},
        {"scrape_options": {"url": "https://b.com"}},
        {"scrape_options": {"excluded_selector": "a", "headers": {"x": "y" * 300_000}}},
    ],
)
async def test_bad_crawl_options_are_refused(client, bad):
    assert (await client.post("/crawl", json={"url": "https://a.com", **bad})).status_code == 422


async def test_page_cap_is_configurable(monkeypatch):
    assert CrawlRequest(url="https://a.com", max_pages=10_000).max_pages == 10_000
    monkeypatch.setattr(settings, "crawl_max_pages", 50)
    with pytest.raises(ValueError, match="at most 50"):
        CrawlRequest(url="https://a.com", max_pages=51)


async def test_runaway_pattern_fails_the_job_instead_of_hanging(fake_redis, monkeypatch):
    slow, path = "(.*a){12}b", "/" + "a" * 500
    with pytest.raises(SlowPatternError):
        PathFilter([slow]).accept("https://a.com" + path)
    pages = {"https://a.com/": _html("Home", [path])}
    job, _ = await asyncio.wait_for(_crawl(monkeypatch, pages, job_id=await _job(), exclude_path_patterns=orjson.dumps([slow]).decode()), 20)
    assert job.status == "failed" and "too long to match" in job.error


async def test_prompt_becomes_settings_that_explicit_fields_override(fake_redis, client):
    plan = CrawlSettings(include_path_patterns=["^/blog/"], max_pages=40, sitemap="include", keywords=["ai"], strategy="best_first")
    with patch("pawgrab.api.crawl.plan_crawl", AsyncMock(return_value=plan)), patch("pawgrab.api.crawl.get_arq_pool", AsyncMock()) as pool:
        resp = await client.post("/crawl", json={"url": "https://a.com", "prompt": "blog posts about AI", "max_pages": 5})
    returned = {k: v for k, v in resp.json()["settings"].items() if v is not None}
    assert returned == {"include_path_patterns": ["^/blog/"], "sitemap": "include", "keywords": ["ai"], "strategy": "best_first"}
    args = pool.return_value.enqueue_job.await_args.args
    assert args[3] == 5 and args[7] == "best_first" and args[10] == '["^/blog/"]'
    assert orjson.loads(fake_redis.data[f"pawgrab:crawl:{args[1]}"]["options"]) == {"sitemap": "include"}


async def test_checkpoint_from_before_the_first_result_drops_everything_stored_later(fake_redis):
    job_id = await _job()
    await manager.save_checkpoint(job_id, visited=set(), queue=[], pages_scraped=0, cookie_jar={})
    await records.append_errors("crawl", job_id, records.error_entry("https://a.com/x", "boom"))
    await manager.append_result("crawl", job_id, {"success": False, "url": "https://a.com/x", "error": "boom"})
    await manager.load_checkpoint(job_id)
    job = await manager.get_job(job_id)
    assert (job.total_results, job.error_count) == (0, 0)


def _slow_sitemap(monkeypatch, *urls, slow_runs=1):
    runs = []

    async def discover(url, *, limit, sitemap, accept):
        runs.append(url)
        found = [u for u in urls if accept(u)]
        if len(runs) <= slow_runs:
            await asyncio.sleep(60)
        return found, "sitemap"

    monkeypatch.setattr("pawgrab.engine.sitemap.discover_urls", discover)


async def test_crawl_killed_while_reading_the_sitemap_reads_it_again(fake_redis, monkeypatch):
    _slow_sitemap(monkeypatch, "https://a.com/mapped")
    pages = {"https://a.com/mapped": _html("Mapped")}
    job_id = await _job({"sitemap": "only"})
    run = asyncio.create_task(_crawl(monkeypatch, pages, job_id=job_id))
    await asyncio.sleep(0.2)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    job, _ = await _crawl(monkeypatch, pages, job_id=job_id, ctx={"job_try": 2})
    assert job.pages_scraped == 1


async def test_cancel_is_noticed_while_reading_the_sitemap(fake_redis, monkeypatch):
    _slow_sitemap(monkeypatch)
    job_id = await _job({"sitemap": "include"})
    run = asyncio.create_task(_crawl(monkeypatch, _linked(1), job_id=job_id))
    await asyncio.sleep(0.2)
    await manager.cancel_job("crawl", job_id)
    job, _ = await asyncio.wait_for(run, 5)
    assert job.status == "cancelled"


async def test_max_duration_covers_reading_the_sitemap(fake_redis, monkeypatch):
    _slow_sitemap(monkeypatch)
    job_id = await _job({"sitemap": "only", "max_duration": 10})
    fake_redis.data[f"pawgrab:crawl:{job_id}"]["started_at"] = str(time.time() - 9.5)
    job, _ = await asyncio.wait_for(_crawl(monkeypatch, _linked(1), job_id=job_id), 5)
    assert job.status == "failed" and "max_duration" in job.error


async def test_pages_of_a_sitemap_that_timed_out_are_still_found_through_links(fake_redis, monkeypatch):
    _slow_sitemap(monkeypatch, "https://a.com/p0")
    monkeypatch.setattr(worker, "_SITEMAP_LOOKUP_S", 0.1)
    job, _ = await _crawl(monkeypatch, _linked(2), job_id=await _job({"sitemap": "include"}))
    assert job.pages_scraped == 3


async def test_resume_with_a_slow_pattern_still_ends_the_job(fake_redis, monkeypatch):
    job_id = await _job()
    await manager.save_checkpoint(job_id, visited=set(), queue=[("https://a.com/" + "a" * 40, 1)], pages_scraped=0, cookie_jar={})
    job, _ = await _crawl(monkeypatch, _linked(1), job_id=job_id, resume=True, exclude_path_patterns='["(a|a)*$b"]')
    assert job.status in ("completed", "failed")


@pytest.mark.parametrize(("url", "kept"), [("https://a.com/other", True), ("https://www.a.com", True), ("https://evil.com", False), ("http://a.com", False)])
async def test_resume_keeps_stored_credentials_on_their_site(fake_redis, client, url, kept):
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock()):
        body = {"url": "https://a.com", "scrape_options": {"headers": {"Authorization": "Bearer t0ken"}}}
        job_id = (await client.post("/crawl", json=body)).json()["job_id"]
        await manager.update_job("crawl", job_id, status="cancelled")
        assert (await client.post("/crawl", json={"url": url, "resume_job_id": job_id})).status_code == 202
    assert ("t0ken" in fake_redis.data[f"pawgrab:crawl:{job_id}"]["options"]) is kept


@pytest.mark.parametrize("pattern", ["(?:a{60000}){60000}", "a{4000000000}", "(?:(?:ab){900}|c){900}", "(?R)", "{e}"])
def test_patterns_that_would_exhaust_memory_are_refused(pattern):
    with pytest.raises(ValueError, match="repeats too much|valid regular expression"):
        CrawlRequest(url="https://a.com", include_path_patterns=[pattern])


@pytest.mark.parametrize("pattern", [r"^/\d{4}/\d{2}/", r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/[0-9a-f]{32}", r"(?i)/blog/.{0,60000}$", "(?:a{3}){9}"])
def test_ordinary_repetitions_are_accepted(pattern):
    assert CrawlRequest(url="https://a.com", include_path_patterns=[pattern]).include_path_patterns == [pattern]


def test_a_long_base_address_does_not_multiply_through_a_page():
    page = f'<base href="https://a.com/{"A" * 100_000}/">' + "".join(f"<a href=x{i}>l</a>" for i in range(1000)) + f'<a href="/{"B" * 5_000}">l</a>'
    links = worker._extract_links(page, "https://a.com/", "https://a.com/", set())
    assert len(links) == 1000 and max(map(len, links)) < 100


async def test_results_keep_earlier_errors_alive(fake_redis, monkeypatch):
    job_id, extended = await _job(), []
    await records.append_errors("crawl", job_id, records.error_entry("https://a.com/x", "boom"))
    monkeypatch.setattr(fake_redis, "expire", AsyncMock(side_effect=lambda key, ttl: extended.append(key)))
    await manager.append_result("crawl", job_id, {"success": True})
    assert manager._errors_key("crawl", job_id) in extended


async def test_a_run_that_ends_late_leaves_the_resumed_one_alone(fake_redis):
    job_id = await _job()
    assert await manager.begin_run("crawl", job_id, "old", 1)
    await manager.prepare_resume(job_id, "new")
    assert await manager.begin_run("crawl", job_id, "new", 1)
    await manager.end_run("crawl", job_id, finished=True, run_id="old")
    assert await manager.is_running("crawl", job_id) and (await records.active_crawls(10))[1] == 1
    await manager.end_run("crawl", job_id, finished=True, run_id="new")
    assert not await manager.is_running("crawl", job_id)
