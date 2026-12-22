import asyncio
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from arq.worker import Retry

from pawgrab.config import settings
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.scrape_service import build_response
from pawgrab.queue import manager, worker
from pawgrab.utils.url_safety import SSRFError


def _html(text, links=(), head=""):
    prose = f"<p>{(text + ' with plenty of ordinary words to read here. ') * 20}</p>"
    return f"<html><head><title>{text}</title>{head}</head><body>{prose}{''.join(f'<a href={u!r}>l</a>' for u in links)}</body></html>"


class Site:
    def __init__(self, pages):
        self.pages = pages
        self.fetched = []
        self.cookies = {}

    async def scrape(self, url, *, formats, hooks, **kwargs):
        self.fetched.append(url)
        self.cookies[url] = kwargs.get("cookies")
        await asyncio.sleep(0)
        page = self.pages.get(url, FetchResult("<html><body><p>Gone</p></body></html>", 404, url))
        if isinstance(page, list):
            page = page.pop(0) if len(page) > 1 else page[0]
        if isinstance(page, Exception):
            raise page
        if isinstance(page, tuple):
            page = FetchResult(page[0], 200, page[1])
        elif isinstance(page, str):
            page = FetchResult(page, 200, url)
        await hooks.fire("after_fetch", url=url, result=page)
        return build_response(page, formats=formats, include_metadata=True)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(worker, "_CRAWL_START_DELAY_S", (0, 0))
    monkeypatch.setattr(worker, "_RETRY_DELAY_S", 0)
    monkeypatch.setattr(worker, "_PERSIST_DELAYS_S", (0, 0))
    monkeypatch.setattr(worker, "crawl_hints", AsyncMock(return_value=(None, [])))
    monkeypatch.setattr("pawgrab.engine.sitemap.discover_urls", AsyncMock(return_value=([], "crawl")))


async def _crawl(monkeypatch, pages, *, url="https://a.com/", max_pages=10, max_depth=3, job_id=None, ctx=None, **kwargs):
    site = pages if isinstance(pages, Site) else Site(pages)
    monkeypatch.setattr(worker, "scrape_url", site.scrape)
    job_id = job_id or await manager.create_job(url, max_pages, max_depth, ["markdown"])
    await worker.crawl_job(ctx or {}, job_id, url, max_pages, max_depth, '["markdown"]', **kwargs)
    return await manager.get_job(job_id), site


async def test_crawl_checks_ssrf_and_robots_for_every_page(fake_redis):
    """Crawling used to fetch the seed without any URL check."""
    job_id = await manager.create_job("http://169.254.169.254/", 5, 1, ["markdown"])
    with patch("pawgrab.engine.scrape_service.fetch_page", AsyncMock()) as fetch:
        await worker.crawl_job({}, job_id, "http://169.254.169.254/", 5, 1, '["markdown"]')
    fetch.assert_not_called()
    job = await manager.get_job(job_id)
    assert job.status == "failed" and "private" in job.error


async def test_batch_extract_checks_urls(fake_redis):
    job_id = await manager.create_batch_extract_job(["http://127.0.0.1:6379/"], "css")
    with patch.object(worker, "fetch_page", AsyncMock()) as fetch:
        await worker.batch_extract_job({}, job_id, '["http://127.0.0.1:6379/"]', "css", "", "", "", '{"a":"a"}', "", "")
    fetch.assert_not_called()


async def test_same_page_under_several_urls_is_stored_once(fake_redis, monkeypatch):
    links = ["/a", "/a/", "/a#top", "/a?utm_source=x", "http://www.a.com/a", "/old", "/print"]
    pages = {
        "https://a.com/": _html("Home", links),
        "https://a.com/a": _html("Alpha"),
        "https://a.com/old": (_html("Alpha"), "https://a.com/a"),
        "https://a.com/print": _html("Alpha", head="<link rel='canonical' href='/a'>"),
    }
    job, site = await _crawl(monkeypatch, pages)
    assert sorted(r.url for r in job.results) == ["https://a.com/", "https://a.com/a"]
    assert len(site.fetched) == 4
    assert job.pages_scraped == 2


async def test_copy_fetched_before_its_canonical_page_is_stored_once(fake_redis, monkeypatch):
    pages = {
        "https://a.com/": _html("Home", ["/print", "/a"]),
        "https://a.com/a": _html("Alpha"),
        "https://a.com/print": _html("Alpha", head="<link rel='canonical' href='/a'>"),
    }
    job, _ = await _crawl(monkeypatch, pages)
    assert job.pages_scraped == 2


async def test_malformed_canonical_does_not_fail_the_crawl(fake_redis, monkeypatch):
    job, _ = await _crawl(monkeypatch, {"https://a.com/": _html("Home", head="<link rel='canonical' href='http://a.com:port/'>")})
    assert job.status == "completed" and job.pages_scraped == 1


async def test_wrong_canonical_does_not_drop_pages(fake_redis, monkeypatch):
    home = "<link rel='canonical' href='https://a.com/'>"
    pages = {"https://a.com/": _html("Home", ["/a", "/b"], home), "https://a.com/a": _html("Alpha", head=home), "https://a.com/b": _html("Beta", head=home)}
    job, _ = await _crawl(monkeypatch, pages)
    assert job.pages_scraped == 3


async def test_seed_redirect_to_www_still_follows_links(fake_redis, monkeypatch):
    pages = {"https://a.com/": (_html("Home", ["/x"]), "https://www.a.com/"), "https://www.a.com/x": _html("X")}
    job, _ = await _crawl(monkeypatch, pages)
    assert job.pages_scraped == 2


async def test_allowed_domains_extend_the_crawl(fake_redis, monkeypatch):
    pages = {"https://a.com/": _html("Home", ["https://docs.a.com/x", "https://other.com/"]), "https://docs.a.com/x": _html("Docs")}
    job, site = await _crawl(monkeypatch, pages, allowed_domains='["a.com","docs.a.com"]')
    assert site.fetched == ["https://a.com/", "https://docs.a.com/x"] and job.pages_scraped == 2


async def test_cookies_stay_on_the_crawled_site(fake_redis, monkeypatch):
    home = FetchResult(_html("Home", ["https://docs.a.com/x", "https://b.com/"]), 200, "https://a.com/", cookies={"sid": "1"})
    pages = {"https://a.com/": home, "https://docs.a.com/x": _html("Docs"), "https://b.com/": _html("B")}
    _, site = await _crawl(monkeypatch, pages, allowed_domains='["a.com","docs.a.com","b.com"]')
    assert site.cookies == {"https://a.com/": None, "https://docs.a.com/x": {"sid": "1"}, "https://b.com/": None}


async def test_redirect_out_of_the_allowed_domains_is_dropped(fake_redis, monkeypatch):
    pages = {"https://a.com/": _html("Home", ["/go"]), "https://a.com/go": (_html("Elsewhere"), "https://evil.com/")}
    job, _ = await _crawl(monkeypatch, pages, allowed_domains='["a.com"]')
    assert [r.url for r in job.results] == ["https://a.com/"]


async def test_hanging_sitemap_lookup_does_not_hold_the_crawl(fake_redis, monkeypatch):
    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr("pawgrab.engine.sitemap.discover_urls", hang)
    monkeypatch.setattr(worker, "_SITEMAP_LOOKUP_S", 0.05)
    job, _ = await asyncio.wait_for(_crawl(monkeypatch, {"https://a.com/": _html("Home")}), 5)
    assert job.status == "completed" and job.pages_scraped == 1


async def test_checkpoint_lives_as_long_as_the_job(fake_redis, monkeypatch):
    """It expired first, and resuming then reported success without crawling anything."""
    ttls = {}

    async def set_(key, value, ex=None):
        ttls[key] = ex

    monkeypatch.setattr(fake_redis, "set", set_)
    await manager.save_checkpoint("a" * 12, visited=set(), queue=[], pages_scraped=1, cookie_jar={})
    assert list(ttls.values()) == [settings.job_ttl_seconds]


async def test_old_jobs_leave_the_index(fake_redis):
    fake_redis.data["pawgrab:crawl:index"] = {"b" * 12: 1000}
    job_id = await manager.create_job("https://a.com/", 1, 1, ["markdown"])
    assert list(fake_redis.data["pawgrab:crawl:index"]) == [job_id]


async def test_batch_extract_stops_a_hanging_page_at_the_time_limit(fake_redis, monkeypatch):
    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(worker, "guard_url", AsyncMock())
    monkeypatch.setattr(worker, "fetch_page", hang)
    monkeypatch.setattr(settings, "worker_job_timeout", 0.1)
    job_id = await manager.create_batch_extract_job(["https://a.com/"], "css")
    await asyncio.wait_for(worker.batch_extract_job({}, job_id, '["https://a.com/"]', "css", "", "", "", '{"a":"a"}', "", ""), 5)
    job = await manager.get_batch_extract_job(job_id)
    assert job.status == "failed" and "time limit" in job.error


@pytest.mark.parametrize("call", [("get", "/crawl"), ("delete", "/crawl/" + "a" * 12), ("get", "/session/x"), ("delete", "/session/x")])
async def test_redis_outage_answers_503(client, call):
    resp = await client.request(*call)
    assert (resp.status_code, resp.json()["code"]) == (503, "queue_unavailable")


async def test_bad_page_is_retried_then_reported_without_failing_the_job(fake_redis, monkeypatch):
    pages = {
        "https://a.com/": _html("Home", ["/flaky", "/dead", "/ok"]),
        "https://a.com/flaky": [ConnectionError("reset"), _html("Flaky")],
        "https://a.com/dead": ConnectionError("reset"),
        "https://a.com/ok": _html("Ok"),
    }
    job, site = await _crawl(monkeypatch, pages)
    assert job.status == "completed" and job.pages_scraped == 3
    assert [(r.url, r.error) for r in job.results if not r.success] == [("https://a.com/dead", "reset")]
    assert site.fetched.count("https://a.com/dead") == 2


async def test_unreachable_seed_fails_the_job(fake_redis, monkeypatch):
    job, _ = await _crawl(monkeypatch, {"https://a.com/": ConnectionError("refused")})
    assert job.status == "failed" and "refused" in job.error


async def test_event_and_store_blips_do_not_fail_the_job(fake_redis, monkeypatch):
    monkeypatch.setattr(worker, "publish_event", AsyncMock(side_effect=ConnectionError("down")))
    flaky = AsyncMock(side_effect=[ConnectionError("down"), None])
    monkeypatch.setattr(worker, "append_result", flaky)
    job, _ = await _crawl(monkeypatch, {"https://a.com/": _html("Home")})
    assert job.status == "completed" and flaky.await_count == 2


async def test_retry_without_checkpoint_starts_over(fake_redis, monkeypatch):
    """A retried job used to resume an empty queue and report success with no pages."""
    job_id = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    await manager.append_result("crawl", job_id, {"success": True, "url": "https://a.com/"})
    job, _ = await _crawl(monkeypatch, {"https://a.com/": _html("Home")}, job_id=job_id, ctx={"job_try": 2})
    assert job.pages_scraped == 1 and job.total_results == 1


async def test_time_limit_checkpoints_and_continues(fake_redis, monkeypatch):
    """arq kills a job at its timeout, which left long crawls 'in_progress' for good."""
    pages = {"https://a.com/": _html("Home", ["/a", "/b"]), "https://a.com/a": _html("A page"), "https://a.com/b": _html("B page")}
    site = Site(pages)
    job_id = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    real = worker._soft_deadline
    monkeypatch.setattr(worker, "_soft_deadline", lambda: 0.0)
    with pytest.raises(Retry):
        await _crawl(monkeypatch, site, job_id=job_id)
    monkeypatch.setattr(worker, "_soft_deadline", real)
    job, _ = await _crawl(monkeypatch, site, job_id=job_id, ctx={"job_try": 2})
    assert job.status == "completed" and job.pages_scraped == 3
    monkeypatch.setattr(worker, "_soft_deadline", lambda: 0.0)
    other = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    job, _ = await _crawl(monkeypatch, site, job_id=other, ctx={"job_try": worker.MAX_TRIES})
    assert job.status == "failed" and "time limit" in job.error


async def test_worker_shutdown_saves_unfinished_pages(fake_redis, monkeypatch):
    started = asyncio.Event()

    class Hanging(Site):
        async def scrape(self, url, **kwargs):
            if url.endswith("/a"):
                started.set()
                await asyncio.sleep(30)
            return await super().scrape(url, **kwargs)

    site = Hanging({"https://a.com/": _html("Home", ["/a"])})
    monkeypatch.setattr(worker, "scrape_url", site.scrape)
    job_id = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    task = asyncio.create_task(worker.crawl_job({}, job_id, "https://a.com/", 10, 3, '["markdown"]'))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    checkpoint = await manager.load_checkpoint(job_id)
    assert checkpoint["queue"] == [("https://a.com/a", 1)] and checkpoint["pages_scraped"] == 1


async def test_cancelled_crawl_can_be_resumed(fake_redis, client, monkeypatch):
    pages = {"https://a.com/": _html("Home")}
    job_id = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    await manager.cancel_job("crawl", job_id)
    job, site = await _crawl(monkeypatch, pages, job_id=job_id)
    assert job.status == "cancelled" and site.fetched == []
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock()):
        resp = await client.post("/crawl", json={"url": "https://a.com/", "resume_job_id": job_id})
    assert resp.status_code == 202
    job, _ = await _crawl(monkeypatch, pages, job_id=job_id, resume=True)
    assert job.status == "completed" and job.pages_scraped == 1


async def test_page_limit_holds_with_concurrent_fetches(fake_redis, monkeypatch):
    links = [f"/p{i}" for i in range(20)]
    pages = {"https://a.com/": _html("Home", links), **{f"https://a.com{p}": _html(f"Page {p}") for p in links}}
    job, site = await _crawl(monkeypatch, pages, max_pages=7)
    assert job.pages_scraped == 7 and len(site.fetched) == 7


async def test_linkless_seed_falls_back_to_sitemap(fake_redis, monkeypatch):
    pages = {"https://a.com/": _html("Home"), "https://a.com/one": _html("One")}
    discover = AsyncMock(return_value=(["https://a.com/", "https://a.com/one", "https://b.com/x"], "sitemap"))
    monkeypatch.setattr("pawgrab.engine.sitemap.discover_urls", discover)
    job, _ = await _crawl(monkeypatch, pages)
    assert job.pages_scraped == 2


async def test_crawl_delay_from_robots_is_honoured(monkeypatch):
    monkeypatch.setattr(worker, "crawl_hints", AsyncMock(return_value=(7.0, [])))
    assert await worker._crawl_pace("https://a.com/") == (1, (7.0, 7.0))


async def test_stream_of_cancelled_job_ends(fake_redis, client):
    job_id = await manager.create_job("https://a.com/", 10, 3, ["markdown"])
    await manager.update_job("crawl", job_id, status=worker.CrawlStatus.CANCELLED)
    resp = await asyncio.wait_for(client.get(f"/crawl/{job_id}/stream"), 5)
    assert resp.text.startswith("event: cancelled")


async def test_batch_failure_of_one_url_is_isolated(fake_redis, monkeypatch):
    async def scrape(url, **kwargs):
        if "bad" in url:
            raise SSRFError("blocked")
        return build_response(FetchResult(_html("Ok"), 200, url), formats=kwargs["formats"], include_metadata=True)

    monkeypatch.setattr(worker, "scrape_url", scrape)
    urls = ["https://bad.com/", "https://ok.com/"]
    job_id = await manager.create_batch_job(urls, ["markdown"])
    await worker.batch_scrape_job({}, job_id, orjson.dumps(urls).decode(), '["markdown"]')
    job = await manager.get_batch_job(job_id)
    assert job.status == "completed" and sorted(r.success for r in job.results) == [False, True]


async def test_batch_time_limit_ends_the_job(fake_redis, monkeypatch):
    async def scrape(url, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(worker, "scrape_url", scrape)
    monkeypatch.setattr(settings, "worker_job_timeout", 0.1)
    job_id = await manager.create_batch_job(["https://a.com/"], ["markdown"])
    await worker.batch_scrape_job({}, job_id, '["https://a.com/"]', '["markdown"]')
    job = await manager.get_batch_job(job_id)
    assert job.status == "failed" and "time limit" in job.error


def test_visible_overlay_links_are_followed():
    html = "<a href='/card' style='position:absolute;opacity:0.9'>c</a><a href='/trap' style='position:absolute;left:-9999px'>t</a>"
    assert worker._extract_links(html, "https://a.com", "https://a.com", set()) == ["https://a.com/card"]


def test_base_href_applies_to_links():
    html = "<html><head><base href='/docs/'></head><body><a href='intro'>i</a></body></html>"
    assert worker._extract_links(html, "https://a.com/x", "https://a.com", set()) == ["https://a.com/docs/intro"]
