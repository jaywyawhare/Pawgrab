import asyncio
import hashlib
import hmac
import time
from unittest.mock import AsyncMock

import orjson
import pytest

from pawgrab.ai.output import LLMNotConfiguredError, schema_error
from pawgrab.config import settings
from pawgrab.engine import fetcher, monitor_targets, monitors, webhook
from pawgrab.engine import monitor_store as store
from pawgrab.engine.monitor_diff import clean_lines, data_change, json_diff, settled_data, settled_text, text_change
from pawgrab.queue import manager, worker
from tests.conftest import FakeRedis, LocalHandler

_FILLER = "".join(f"<p>Paragraph {i} explains our plans in enough detail for readers to follow along without rendering.</p>" for i in range(30))


class _Transaction:
    def __init__(self, redis):
        self._redis, self._queued = redis, None

    def multi(self):
        self._queued = []

    def __getattr__(self, name):
        method = getattr(self._redis, name)
        if self._queued is None:
            return method
        return lambda *args, **kwargs: self._queued.append(method(*args, **kwargs))

    async def commit(self):
        for call in self._queued or []:
            await call


class MonitorRedis(FakeRedis):
    async def transaction(self, func, *watches, value_from_callable=False):
        pipe = _Transaction(self)
        value = await func(pipe)
        await pipe.commit()
        return value

    async def hset(self, key, field=None, value=None, mapping=None):
        await super().hset(key, field, value, {k: getattr(v, "value", v) for k, v in (mapping or {}).items()})


class _Pool:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, *args, _job_id):
        self.jobs.append((name, *args))


@pytest.fixture
def redis(monkeypatch):
    fake = MonitorRedis()
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=fake))
    return fake


@pytest.fixture
def pool(monkeypatch):
    queue = _Pool()
    monkeypatch.setattr("pawgrab.api.monitors.get_arq_pool", AsyncMock(return_value=queue))
    return queue


class Site:
    def __init__(self, serve):
        self.pages, self.hits, self.posts = {}, [], []
        self.hook_status = 200
        site = self

        class Handler(LocalHandler):
            def do_GET(self):  # noqa: N802
                site.hits.append(self.path)
                page = site.pages.get(self.path, (404, "not found"))
                if isinstance(page, list):
                    page = page.pop(0) if len(page) > 1 else page[0]
                status, body = page if isinstance(page, tuple) else (200, page)
                if status in (301, 302):
                    return self.reply(status=status, Location=body)
                kind = "application/xml" if self.path.endswith(".xml") else "text/html"
                self.reply(body, status, kind)

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                site.posts.append((dict(self.headers), body))
                self.reply(status=site.hook_status)

        self.url = serve(Handler).base

    @property
    def events(self):
        return [orjson.loads(body) for _, body in self.posts]


@pytest.fixture
async def site(serve, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_rpm", 10_000)
    fetcher._sessions.clear()
    yield Site(serve)
    await fetcher.close_sessions()


def _page(body):
    return f"<html><head><title>Pricing</title></head><body><nav>Home</nav><main><h1>Pricing</h1>{body}{_FILLER}</main></body></html>"


@pytest.fixture(autouse=True)
def _no_confirm_delay(monkeypatch):
    monkeypatch.setattr(monitors, "_CONFIRM_DELAY_S", 0)


async def _create(client, target, **extra):
    response = await client.post("/monitors", json={"name": "Test", "target": target, **extra})
    assert response.status_code == 201, response.text
    return response.json()["monitor_id"]


async def _work(pool):
    """Carry out everything queued, as the worker would."""
    while pool.jobs:
        name, *args = pool.jobs.pop(0)
        await getattr(worker, name)({}, *args)


async def _run(client, pool, monitor_id):
    run = (await client.post(f"/monitors/{monitor_id}/run")).json()
    await _work(pool)
    return (await client.get(f"/monitors/{monitor_id}/runs/{run['run_id']}")).json()


async def _changes(client, monitor_id):
    return (await client.get(f"/monitors/{monitor_id}/changes")).json()["changes"]


async def test_page_monitor_stores_a_baseline_then_reports_a_change_once(client, redis, pool, site):
    site.pages["/p"] = _page("<p>Pro costs $19 per month</p>")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, webhook_url=f"{site.url}/hook")
    await _work(pool)
    first = (await client.get(f"/monitors/{monitor_id}", params={"include_snapshot": True})).json()
    assert first["baseline_at"] and "Pro costs $19" in first["snapshot"]["text"] and not site.posts
    assert (await _run(client, pool, monitor_id))["change_id"] is None

    site.pages["/p"] = _page("<p>Pro costs $24 per month</p>")
    run = await _run(client, pool, monitor_id)
    (change,) = await _changes(client, monitor_id)
    assert run["change_id"] == change["change_id"] and not run["baseline"]
    assert "-Pro costs $19 per month\n+Pro costs $24 per month" in change["diff"]
    assert (change["added_count"], change["removed_count"]) == (1, 1)
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    assert [event["event"] for event in site.events] == ["monitor.changed"]
    assert site.events[0]["change"]["change_id"] == change["change_id"]


async def test_css_regions_and_ignore_patterns_hide_everything_else(client, redis, pool, site):
    def page(price, note, stamp):
        return _page(f'<div id="price"><b>{price}</b><i class="note">{note}</i><span>Updated {stamp}</span></div><p>{note}</p>')

    site.pages["/p"] = page("$1", "a", "10:01")
    target = {"type": "page", "url": f"{site.url}/p", "include_selectors": ["#price"], "exclude_selectors": [".note"], "ignore_patterns": [r"\d+:\d+"]}
    monitor_id = await _create(client, target)
    await _work(pool)
    site.pages["/p"] = page("$1", "other words", "11:47")
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    site.pages["/p"] = page("$2", "other words", "11:47")
    assert (await _run(client, pool, monitor_id))["change_id"]


@pytest.mark.parametrize(
    "reply",
    [
        (500, "oops"),
        (404, _page("<p>Not found</p>")),
        (403, "<html><title>Just a moment...</title><body>Checking your browser cf-challenge</body></html>"),
        (302, "/login"),
        "<html><body></body></html>",
        _page("<p>The region is gone</p>"),
    ],
    ids=["server-error", "not-found", "blocked", "login", "empty", "region-missing"],
)
async def test_failed_checks_are_not_changes_and_keep_the_snapshot(client, redis, pool, site, monkeypatch, reply):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay: real_sleep(min(delay, 0.01)))
    site.pages["/login"] = _page('<div id="price">Sign in to continue</div>')
    site.pages["/p"] = _page('<div id="price">Pro costs $19</div>')
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p", "include_selectors": ["#price"], "wait_for_js": False}, webhook_url=f"{site.url}/hook")
    await _work(pool)
    before = await store.get_snapshot(monitor_id)

    site.pages["/p"] = reply
    for _ in range(2):
        run = await _run(client, pool, monitor_id)
        assert run["status"] == "failed" and run["error"]["message"], run
    monitor = (await client.get(f"/monitors/{monitor_id}")).json()
    assert monitor["consecutive_failures"] == 2 and monitor["last_error"] == run["error"]
    assert await _changes(client, monitor_id) == [] and await store.get_snapshot(monitor_id) == before

    site.pages["/p"] = _page('<div id="price">Pro costs $19</div>')
    await _run(client, pool, monitor_id)
    monitor = (await client.get(f"/monitors/{monitor_id}")).json()
    assert monitor["consecutive_failures"] == 0 and monitor["last_error"] is None
    assert [event["event"] for event in site.events] == ["monitor.failed", "monitor.recovered"]


async def test_content_that_differs_on_every_load_is_not_a_change(client, redis, pool, site):
    site.pages["/p"] = [_page(f"<p>Quote of the moment number {i}</p><p>Pro costs $19</p>") for i in range(20)]
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"})
    await _work(pool)
    for _ in range(3):
        assert (await _run(client, pool, monitor_id))["change_id"] is None


async def test_a_difference_that_is_gone_on_the_second_look_is_not_a_change(client, redis, pool, site):
    normal, glitch = _page("<p>Pro costs $19</p>"), _page("<p>Prices are loading</p>")
    site.pages["/p"] = normal
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"})
    await _work(pool)
    site.pages["/p"] = [glitch, normal]
    assert (await _run(client, pool, monitor_id))["change_id"] is None


async def test_a_rendered_page_is_not_compared_with_its_static_text(client, redis, pool, site, monkeypatch):
    static = _page("<p>Prices are loading</p>")
    site.pages["/p"] = static
    real_fetch, rendering = fetcher.fetch_page, True

    async def fetch(url, **kwargs):
        result = await real_fetch(url, **{**kwargs, "wait_for_js": False})
        if rendering:
            result.html, result.used_browser = static.replace("Prices are loading", "Pro costs $19"), True
        return result

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"})
    await _work(pool)
    assert "Pro costs $19" in (await store.get_snapshot(monitor_id))["text"]
    rendering = False
    run = await _run(client, pool, monitor_id)
    assert run["status"] == "failed" and run["error"]["code"] == "browser_unavailable" and await _changes(client, monitor_id) == []


def _sitemap(*paths, base, kind="urlset", item="url"):
    entries = "".join(f"<{item}><loc>{base}{path}</loc></{item}>" for path in paths)
    return f'<?xml version="1.0" encoding="UTF-8"?><{kind} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</{kind}>'


async def test_sitemap_monitor_reports_urls_and_survives_a_broken_child(client, redis, pool, site):
    site.pages["/sitemap.xml"] = _sitemap("/a.xml", "/b.xml", base=site.url, kind="sitemapindex", item="sitemap")
    site.pages["/a.xml"] = _sitemap("/blog/1", "/blog/2/", "/tag/x", base=site.url)
    site.pages["/b.xml"] = _sitemap("/docs/1", base=site.url)
    monitor_id = await _create(client, {"type": "sitemap", "url": site.url, "exclude_path_patterns": ["^/tag/"]})
    await _work(pool)
    assert (await store.get_snapshot(monitor_id))["urls"] == [f"{site.url}{path}" for path in ("/blog/1", "/blog/2", "/docs/1")]

    healthy = site.pages["/b.xml"]
    for broken in ((503, "busy"), "<html>maintenance</html>"):
        site.pages["/b.xml"] = broken
        assert (await _run(client, pool, monitor_id))["status"] == "failed"
    assert await _changes(client, monitor_id) == []

    site.pages["/b.xml"] = healthy
    site.pages["/a.xml"] = _sitemap("/blog/2", "/blog/3", "/tag/y", base=site.url)
    await _run(client, pool, monitor_id)
    (change,) = await _changes(client, monitor_id)
    assert change["added_urls"] == [f"{site.url}/blog/3"] and change["removed_urls"] == [f"{site.url}/blog/1"]


async def test_a_listed_sitemap_that_goes_missing_is_a_failure(client, redis, pool, site):
    site.pages["/sitemap.xml"] = _sitemap("/a.xml", "/b.xml", "/never.xml", base=site.url, kind="sitemapindex", item="sitemap")
    site.pages["/a.xml"], site.pages["/b.xml"] = _sitemap("/1", base=site.url), _sitemap("/2", base=site.url)
    monitor_id = await _create(client, {"type": "sitemap", "url": site.url})
    await _work(pool)
    del site.pages["/b.xml"]
    run = await _run(client, pool, monitor_id)
    assert run["status"] == "failed" and "/b.xml" in run["error"]["message"] and await _changes(client, monitor_id) == []
    site.pages["/sitemap.xml"] = _sitemap("/a.xml", base=site.url, kind="sitemapindex", item="sitemap")
    await _run(client, pool, monitor_id)
    assert (await _changes(client, monitor_id))[0]["removed_urls"] == [f"{site.url}/2"]


async def test_a_sitemap_of_another_site_is_a_failure(client, redis, pool, site):
    site.pages["/sitemap.xml"] = _sitemap("/1", base="https://example.com")
    monitor_id = await _create(client, {"type": "sitemap", "url": f"{site.url}/sitemap.xml"})
    await _work(pool)
    assert "lists no pages" in (await client.get(f"/monitors/{monitor_id}")).json()["last_error"]["message"]


def test_slow_path_patterns_stop_after_a_fixed_time(monkeypatch):
    monkeypatch.setattr(monitor_targets, "_FILTER_BUDGET_S", 0.3)
    urls = [f"https://example.com/{'a' * n}!" for n in range(24, 80)]
    started = time.monotonic()
    with pytest.raises(monitor_targets.CheckError, match="too long"):
        monitor_targets._watched_urls(urls, {"url": "https://example.com", "include_path_patterns": ["^/(a|aa)+$"], "exclude_path_patterns": []})
    assert time.monotonic() - started < 3


async def test_sitemap_that_is_being_rebuilt_is_not_a_change(client, redis, pool, site):
    full, partial = _sitemap("/1", "/2", base=site.url), _sitemap("/1", base=site.url)
    site.pages["/sitemap.xml"] = full
    monitor_id = await _create(client, {"type": "sitemap", "url": f"{site.url}/sitemap.xml"})
    await _work(pool)
    site.pages["/sitemap.xml"] = [partial, full]
    assert (await _run(client, pool, monitor_id))["change_id"] is None


class _LLM:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def prompt_limit(self):
        return 100_000

    async def extract(self, content, prompt, schema_hint=None, json_schema=None):
        self.calls.append((content, prompt))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


_SCHEMA = {"type": "object", "properties": {"plan": {"type": "string"}, "price": {"type": "number"}}, "required": ["plan", "price"]}


async def test_extract_monitor_reports_fields_and_skips_the_llm_on_unchanged_pages(client, redis, pool, site, monkeypatch):
    llm = _LLM({"plan": "Pro", "price": 19}, {"plan": "Pro", "price": 24}, {"plan": "Professional", "price": 24}, {"plan": "Pro", "price": 24})
    monkeypatch.setattr(monitor_targets, "get_provider", lambda: llm)
    site.pages["/p"] = _page("<p>Pro $19</p>")
    monitor_id = await _create(client, {"type": "extract", "url": f"{site.url}/p", "json_schema": _SCHEMA})
    await _work(pool)
    await _run(client, pool, monitor_id)
    assert len(llm.calls) == 1

    site.pages["/p"] = _page("<p>Pro $24</p>")
    await _run(client, pool, monitor_id)
    (change,) = await _changes(client, monitor_id)
    assert change["fields"] == [{"path": "$.price", "change": "modified", "old": 19, "new": 24}]
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    assert not llm.replies


@pytest.mark.parametrize("reply", [RuntimeError("model overloaded: key sk-123"), {"plan": None, "price": 1}, {"price": 3}, [1]])
async def test_failed_extraction_is_not_a_change(client, redis, pool, site, monkeypatch, reply):
    llm = _LLM({"plan": "Pro", "price": 19}, reply)
    monkeypatch.setattr(monitor_targets, "get_provider", lambda: llm)
    site.pages["/p"] = _page("<p>Pro $19</p>")
    monitor_id = await _create(client, {"type": "extract", "url": f"{site.url}/p", "json_schema": _SCHEMA})
    await _work(pool)
    site.pages["/p"] = _page("<p>Pro $24</p>")
    run = await _run(client, pool, monitor_id)
    assert run["status"] == "failed" and "sk-123" not in str(run)
    assert (await store.get_snapshot(monitor_id))["data"] == {"plan": "Pro", "price": 19}


@pytest.mark.parametrize("price", [10**30, 19])
async def test_a_baseline_that_cannot_be_stored_ends_the_run(client, redis, pool, site, monkeypatch, price):
    monkeypatch.setattr(monitor_targets, "get_provider", lambda: _LLM({"plan": "Pro" if price > 19 else "\ud800", "price": price}))
    site.pages["/p"] = _page("<p>Pro</p>")
    monitor_id = await _create(client, {"type": "extract", "url": f"{site.url}/p", "json_schema": _SCHEMA})
    await _work(pool)
    monitor = (await client.get(f"/monitors/{monitor_id}")).json()
    assert monitor["last_error"]["code"] == "extraction_failed" and monitor["active_run_id"] is None and monitor["baseline_at"] is None


def test_a_schema_check_never_fetches_references_and_limits_patterns(site):
    pytest.importorskip("jsonschema")
    assert schema_error({"a": 1}, {"type": "object", "properties": {"a": {"$ref": f"{site.url}/schema"}}})
    assert not site.hits
    started = time.monotonic()
    assert schema_error({"a": "a" * 200 + "!"}, {"type": "object", "properties": {"a": {"type": "string", "pattern": "^(a|aa)+$"}}})
    assert time.monotonic() - started < 5
    assert schema_error({"a": "ab"}, {"type": "object", "properties": {"a": {"pattern": "^b"}}}) and not schema_error({"a": "ab"}, {"properties": {"a": {"pattern": "b"}}})


def _serp(*names, engines=("bing",), served_by=("bing",)):
    results = [{"link": f"https://{name}.com/post/?utm=1", "title": name.title(), "snippet": "text", "engines": list(engines)} for name in names]
    return {"results": results, "served_by": list(served_by)}


async def test_search_monitor_reports_results_not_seen_before(client, redis, pool, monkeypatch):
    found = AsyncMock(return_value=_serp("one", "two"))
    monkeypatch.setattr(monitor_targets, "run_search", found)
    monitor_id = await _create(client, {"type": "search", "query": "pawgrab", "exclude_domains": ["WWW.Spam.com"]})
    await _work(pool)
    found.return_value = _serp("two", "three", "spam")
    await _run(client, pool, monitor_id)
    (change,) = await _changes(client, monitor_id)
    assert [hit["title"] for hit in change["new_results"]] == ["Three"]
    found.return_value = _serp("one", "three")
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    found.return_value = {"results": [], "served_by": []}
    assert (await _run(client, pool, monitor_id))["error"]["code"] == "search_failed"


async def test_a_fallback_engine_extends_the_known_results_silently(client, redis, pool, monkeypatch):
    found = AsyncMock(return_value=_serp("one"))
    monkeypatch.setattr(monitor_targets, "run_search", found)
    monitor_id = await _create(client, {"type": "search", "query": "pawgrab"})
    await _work(pool)
    found.return_value = _serp("four", "five", engines=("mojeek",), served_by=("mojeek",))
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    found.return_value = _serp("four", "six", engines=("mojeek",), served_by=("mojeek",))
    assert (await _run(client, pool, monitor_id))["change_id"]


async def test_search_results_swapping_ranks_at_the_cut_are_not_new(client, redis, pool, monkeypatch):
    found = AsyncMock(return_value=_serp("one", "two", "three"))
    monkeypatch.setattr(monitor_targets, "run_search", found)
    monitor_id = await _create(client, {"type": "search", "query": "pawgrab", "num_results": 2})
    await _work(pool)
    found.return_value = _serp("one", "three", "two", "late")
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    found.side_effect = [_serp("glitch", "one", "two"), _serp("one", "two")]
    assert (await _run(client, pool, monitor_id))["change_id"] is None
    found.side_effect, found.return_value = None, _serp("late", "one", "two")
    await _run(client, pool, monitor_id)
    assert [hit["title"] for hit in (await _changes(client, monitor_id))[0]["new_results"]] == ["Late"]


async def test_goal_decides_whether_a_change_matters(client, redis, pool, site, monkeypatch):
    llm = _LLM({"matters": False, "reason": "Only wording"}, RuntimeError("down"), {"matters": True, "reason": "Price went up"})
    monkeypatch.setattr(monitor_targets, "get_provider", lambda: llm)
    site.pages["/p"] = _page("<p>Pro costs $19</p>")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, goal="Tell me about price changes")
    await _work(pool)
    site.pages["/p"] = _page("<p>The Pro plan costs $19</p>")
    run = await _run(client, pool, monitor_id)
    assert run["change_id"] is None and run["judgment"] == {"matters": False, "reason": "Only wording"}
    assert "+The Pro plan costs $19" in llm.calls[0][0] and "Tell me about price changes" in llm.calls[0][1]

    site.pages["/p"] = _page("<p>The Pro plan costs $24</p>")
    assert (await _run(client, pool, monitor_id))["error"]["code"] == "llm_unavailable"
    assert await _changes(client, monitor_id) == []
    await _run(client, pool, monitor_id)
    (change,) = await _changes(client, monitor_id)
    assert change["judgment"]["reason"] == "Price went up" and "-The Pro plan costs $19" in change["diff"]


async def test_goal_keeps_only_the_relevant_search_results(client, redis, pool, monkeypatch):
    llm = _LLM({"matters": True, "reason": "A launch", "relevant": [2]}, LLMNotConfiguredError("no key"))
    monkeypatch.setattr(monitor_targets, "get_provider", lambda: llm)
    found = AsyncMock(return_value=_serp("one"))
    monkeypatch.setattr(monitor_targets, "run_search", found)
    monitor_id = await _create(client, {"type": "search", "query": "pawgrab"}, goal="Launches")
    await _work(pool)
    found.return_value = _serp("two", "three")
    await _run(client, pool, monitor_id)
    assert [hit["title"] for hit in (await _changes(client, monitor_id))[0]["new_results"]] == ["Three"]
    found.return_value = _serp("four")
    assert (await _run(client, pool, monitor_id))["error"]["code"] == "llm_unavailable"


async def test_a_slot_runs_once_and_waits_for_the_unfinished_run(client, redis, pool, site):
    site.pages["/p"] = _page("")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, schedule={"interval_minutes": 5})
    assert len(pool.jobs) == 1
    due = (await client.get(f"/monitors/{monitor_id}")).json()["next_run_at"]
    assert 200 < due - time.time() <= 300
    assert await monitors.run_due_monitors(pool) == 0

    slot = int(time.time()) - 1
    await redis.hset(f"pawgrab:monitors:{monitor_id}", "next_run_at", slot)
    await redis.zadd("pawgrab:monitors:due", {monitor_id: slot})
    claims = await asyncio.gather(*(store.claim_run(monitor_id, "schedule", slot) for _ in range(3)))
    active = (await client.get(f"/monitors/{monitor_id}")).json()["active_run_id"]
    assert claims == [active, None, None]
    assert (await client.post(f"/monitors/{monitor_id}/run")).json()["run_id"] == active
    assert (await client.get(f"/monitors/{monitor_id}/runs")).json()["total"] == 1


async def test_lost_runs_are_requeued_then_reported_as_failed(client, redis, pool, site):
    site.pages["/p"] = _page("")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, webhook_url=f"{site.url}/hook")
    ((_, _, run_id),) = pool.jobs
    pool.jobs.clear()
    redis.data["pawgrab:monitors:inflight"][f"{monitor_id}:{run_id}"] = 1
    await monitors.run_due_monitors(pool)
    assert pool.jobs == [("monitor_job", monitor_id, run_id)]

    await store.begin_run(monitor_id, run_id)
    redis.data["pawgrab:monitors:inflight"][f"{monitor_id}:{run_id}"] = 1
    await monitors.run_due_monitors(pool)
    assert (await store.get_run(monitor_id, run_id))["status"] == "failed"
    assert (await client.get(f"/monitors/{monitor_id}")).json()["active_run_id"] is None
    assert await store.finish_run(monitor_id, run_id, 1, snapshot={"text": "late"}) == []
    assert await store.get_snapshot(monitor_id) is None


async def test_pause_resume_retarget_and_delete(client, redis, pool, site):
    site.pages["/p"], site.pages["/q"] = _page("<p>one</p>"), _page("<p>two</p>")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, goal="Prices")
    path = f"/monitors/{monitor_id}"
    paused = (await client.patch(path, json={"status": "paused", "goal": None})).json()
    assert paused["next_run_at"] is None and paused["goal"] is None and paused["name"] == "Test"
    await _work(pool)
    assert (await client.get(f"{path}/runs")).json()["runs"][0]["status"] == "skipped"
    assert await monitors.run_due_monitors(pool) == 0
    await client.patch(path, json={"status": "active"})
    assert await monitors.run_due_monitors(pool) == 1

    old_run = pool.jobs.pop()
    monitor = await store.begin_run(*old_run[1:])
    await client.patch(path, json={"target": {"type": "page", "url": f"{site.url}/q"}})
    await store.finish_run(monitor_id, old_run[2], monitor["version"], snapshot={"text": "of the old target"})
    assert await store.get_snapshot(monitor_id) is None
    assert await monitors.run_due_monitors(pool) == 1
    await _work(pool)
    detail = (await client.get(path, params={"include_snapshot": True})).json()
    assert "two" in detail["snapshot"]["text"] and await _changes(client, monitor_id) == []

    await client.post(f"{path}/run")
    assert (await client.delete(path)).status_code == 200
    await _work(pool)
    assert (await client.get(path)).status_code == 404 and (await client.delete(path)).status_code == 404
    assert not [key for key, value in redis.data.items() if monitor_id in key and value]
    assert (await client.get("/monitors")).json()["total"] == 0


async def test_a_new_target_starts_without_the_failures_of_the_old_one(client, redis, pool, site):
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/gone"}, webhook_url=f"{site.url}/hook")
    await _work(pool)
    monitor = (await client.patch(f"/monitors/{monitor_id}", json={"target": {"type": "page", "url": f"{site.url}/also-gone"}})).json()
    assert monitor["consecutive_failures"] == 0 and monitor["last_error"] is None
    await _run(client, pool, monitor_id)
    assert [event["target"]["url"] for event in site.events] == [f"{site.url}/gone", f"{site.url}/also-gone"]


async def test_undelivered_events_are_retried_with_the_same_id_and_signature(client, redis, pool, site, monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "s3cret")
    monkeypatch.setattr(settings, "webhook_retries", 0)
    site.pages["/p"] = _page("<p>one</p>")
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/p"}, webhook_url=f"{site.url}/hook")
    await _work(pool)
    site.pages["/p"], site.hook_status = _page("<p>two</p>"), 503
    await _run(client, pool, monitor_id)
    await monitors.deliver_due_events()
    assert len(site.posts) == 1
    (event_id,) = redis.data["pawgrab:monitors:outbox"]
    redis.data["pawgrab:monitors:outbox"][event_id], site.hook_status = 1, 200
    await asyncio.gather(monitors.deliver_due_events(), monitors.deliver_due_events())
    assert len(site.posts) == 2 and [event["event_id"] for event in site.events] == [event_id] * 2
    headers, body = site.posts[1]
    signed = f"{headers['X-Pawgrab-Timestamp']}.".encode() + body
    assert headers["X-Pawgrab-Signature"] == "sha256=" + hmac.new(b"s3cret", signed, hashlib.sha256).hexdigest()
    assert not redis.data["pawgrab:monitors:outbox"] and not redis.data["pawgrab:monitors:events"]


async def test_events_are_given_up_after_the_last_attempt(client, redis, pool, site, monkeypatch):
    monkeypatch.setattr(webhook.settings, "webhook_retries", 0)
    site.hook_status = 500
    monitor_id = await _create(client, {"type": "page", "url": f"{site.url}/missing"}, webhook_url=f"{site.url}/hook")
    await _work(pool)
    for _ in range(10):
        for event_id in redis.data["pawgrab:monitors:outbox"]:
            redis.data["pawgrab:monitors:outbox"][event_id] = 1
        await monitors.deliver_due_events()
    assert len(site.posts) == 5
    assert (await client.get(f"/monitors/{monitor_id}")).json()["undelivered_events"] == 1


async def test_history_is_bounded(client, redis, pool, monkeypatch):
    monkeypatch.setattr(store, "_KEEP_RUNS", 3)
    monkeypatch.setattr(store, "_KEEP_CHANGES", 2)
    count = iter(range(100))
    monkeypatch.setattr(monitor_targets, "run_search", AsyncMock(side_effect=lambda *a, **k: _serp(f"site{(next(count) + 1) // 2}")))
    monitor_id = await _create(client, {"type": "search", "query": "x"})
    await _work(pool)
    for _ in range(6):
        await _run(client, pool, monitor_id)
    runs = (await client.get(f"/monitors/{monitor_id}/runs", params={"limit": 2})).json()
    assert runs["total"] == 3 and runs["has_next"] and runs["runs"][0]["created_at"] >= runs["runs"][1]["created_at"]
    assert len(redis.data[f"pawgrab:monitors:{monitor_id}:runs"]) == 3
    changes = (await client.get(f"/monitors/{monitor_id}/changes")).json()
    assert changes["total"] == 2 and changes["changes"][0]["new_results"][0]["title"] == "Site6"


def _object(**properties):
    return {"type": "object", "properties": properties}


async def test_monitor_limit(client, redis, pool, monkeypatch):
    monkeypatch.setattr(settings, "monitors_max", 1)
    await _create(client, {"type": "search", "query": "x"})
    response = await client.post("/monitors", json={"name": "b", "target": {"type": "search", "query": "y"}})
    assert response.status_code == 409


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"target": {"type": "page", "url": "http://169.254.169.254/latest"}}, 400),
        ({"target": {"type": "page", "url": "https://example.com"}, "webhook_url": "http://localhost/x"}, 400),
        ({"target": {"type": "page", "url": "https://example.com", "ignore_patterns": ["("]}}, 422),
        ({"target": {"type": "page", "url": "https://example.com", "include_selectors": ["div["]}}, 422),
        ({"target": {"type": "page", "url": "https://example.com", "goal": "misplaced"}}, 422),
        ({"target": {"type": "extract", "url": "https://example.com", "json_schema": {"type": "array"}}}, 422),
        ({"target": {"type": "search", "query": "x"}, "schedule": {"cron": "61 * * * *"}}, 422),
        ({"target": {"type": "search", "query": "x"}, "schedule": {"cron": "0 9 * * *", "interval_minutes": 5}}, 422),
        ({"target": {"type": "search", "query": "x"}, "schedule": {"cron": "0 9 * * *", "timezone": "Mars/Base"}}, 422),
        ({"target": {"type": "search", "query": "x"}, "schedule": {"interval_minutes": 0}}, 422),
        ({"target": {"type": "search", "query": "x"}, "schedule": {"cron": "* * * * * 0 2099"}}, 422),
        ({"target": {"type": "search", "query": "x", "include_domains": ["https://example.com/"]}}, 422),
        ({"target": {"type": "extract", "url": "https://example.com", "json_schema": _object(a={"maximum": 10**30})}}, 422),
        ({"target": {"type": "extract", "url": "https://example.com", "json_schema": _object(a={"$ref": "http://10.0.0.1/s"})}}, 422),
        ({"target": {"type": "extract", "url": "https://example.com", "json_schema": {**_object(a={}), "required": None}}}, 422),
        ({"target": {"type": "extract", "url": "https://example.com", "json_schema": {**_object(a={}), "patternProperties": {"^x": {}}}}}, 422),
    ],
)
async def test_bad_monitors_are_refused(client, redis, pool, body, status):
    response = await client.post("/monitors", json={"name": "x", **body})
    assert response.status_code == status, response.text
    assert (await client.get("/monitors")).json()["total"] == 0


async def test_internal_keys_are_not_reachable_as_monitors(client, redis):
    assert (await client.get("/monitors/events")).status_code == 422
    assert (await client.delete("/monitors/index")).status_code == 422


async def test_redis_outage_is_a_503(client):
    assert (await client.get("/monitors")).status_code == 503


async def test_a_private_target_is_refused_again_when_it_runs(redis):
    target = {"type": "page", "url": "http://127.0.0.1:1/x", "ignore_patterns": [], "wait_for_js": None}
    monitor_id = await store.create_monitor({"name": "x", "target": target, "schedule": {"interval_minutes": 5}, "goal": None, "webhook_url": None})
    run_id = await store.claim_run(monitor_id, "manual")
    await monitors.execute_run(monitor_id, run_id, browser_pool=None, proxy_pool=None)
    run = await store.get_run(monitor_id, run_id)
    assert run["status"] == "failed" and "private" in run["error"]["message"]


def test_next_run_time_skips_missed_slots_and_honours_the_time_zone():
    now = int(time.time())
    assert now < store.next_run_time({"interval_minutes": 10}, now - 6_000) <= now + 600
    assert (store.next_run_time({"interval_minutes": 10}, now - 6_100) - now + 6_100) % 600 == 0
    utc = store.next_run_time({"cron": "30 9 * * *", "timezone": "UTC"}, now)
    kolkata = store.next_run_time({"cron": "30 9 * * *", "timezone": "Asia/Kolkata"}, now)
    assert (utc - kolkata) % 86_400 == 19_800


def test_clean_lines_drops_noise():
    assert clean_lines("  a \u00a0 b\u200b\r\n\r\n\tc  \nUpdated 5 min ago\n", [r"^Updated .*$"]) == "a b\nc"
    with pytest.raises(TimeoutError):
        clean_lines("a" * 50_000 + "!", [r"(a|aa)+$"])


def test_settled_text_keeps_stable_changes_among_unstable_ones():
    old = "views 1\nprice 19\nx\nBuy\ny\nBuy\nend"
    assert settled_text(old, "views 2\nprice 24\nx\nBuy\ny\nBuy\nend", "views 3\nprice 24\nx\nBuy\ny\nBuy\nend").split("\n")[1] == "price 24"
    assert settled_text(old, "views 2\nprice 19\nx\ny\nBuy\nend", "views 3\nprice 19\nx\ny\nBuy\nend") == "views 1\nprice 19\nx\ny\nBuy\nend"
    assert settled_text(old, old, "price 19") == old


def test_text_change_is_bounded():
    change = text_change("\n".join(f"old {i}" for i in range(3000)), "\n".join(f"new {i} " + "x" * 300 for i in range(3000)))
    assert change["truncated"] and len(change["diff"]) <= 40_000 and change["added_count"] == change["removed_count"] == 3000
    assert text_change("a\nb", "a\nc")["diff"].splitlines()[1:] == [" a", "-b", "+c"]


def test_json_diff_matches_list_items_by_identity():
    old = {"plans": [{"name": "Pro", "price": 19}, {"name": "Team", "price": 49}], "tags": ["a", "b"], "gone": 1}
    new = {"plans": [{"name": "Max", "price": 99}, {"name": "Team", "price": 49.0}, {"name": "Pro", "price": 24}], "tags": ["b", "c", "a"]}
    assert sorted(json_diff(old, new), key=lambda c: c["path"]) == [
        {"path": "$.gone", "change": "removed", "old": 1},
        {"path": "$.plans[name=Max]", "change": "added", "new": {"name": "Max", "price": 99}},
        {"path": "$.plans[name=Pro].price", "change": "modified", "old": 19, "new": 24},
        {"path": "$.tags[]", "change": "added", "new": "c"},
    ]
    assert json_diff({"a": "x  y", "b": [49, "x  y"]}, {"a": "x y", "b": ["x y", 49.0]}) == []
    assert data_change({}, {str(i): "v" * 5000 for i in range(300)})["added_count"] == 300


def test_settled_data_keeps_old_values_where_extractions_disagree():
    old = {"a": 1, "text": "five items", "keep": 0}
    first, second = {"a": 2, "text": "5 items", "keep": 0, "flaky": 1}, {"a": 2, "text": "Five things", "keep": 0}
    assert settled_data(old, first, second) == {"a": 2, "text": "five items", "keep": 0}
    assert settled_data(old, {"a": 1}, {"a": 1}) == {"a": 1}


def test_worker_registers_the_monitor_jobs():
    from arq.worker import Worker

    built = Worker(functions=worker.WorkerSettings.functions, cron_jobs=worker.WorkerSettings.cron_jobs, handle_signals=False)
    assert {"monitor_job", "cron:run_monitors", "cron:send_monitor_events"} <= set(built.functions)
    assert built.functions["monitor_job"].keep_result_s == 0
