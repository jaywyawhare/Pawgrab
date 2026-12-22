import asyncio
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from pawgrab.api import firecrawl_compat as compat
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.metrics import metrics
from pawgrab.main import APIKeyMiddleware, app, create_app, settings
from pawgrab.models.crawl import CrawlStatus
from pawgrab.models.firecrawl_compat import CrawlRequest, ScrapeOptions, ScrapeRequest
from pawgrab.queue import manager

PAGE = """<html lang="en"><head><title>Otter survey</title>
<meta name="description" content="River counts"><meta property="og:title" content="OG otter">
<link rel="icon" href="/fav.ico"></head><body>
<nav><a href="/about">About</a></nav>
<article><h1>Otter survey</h1>
<p>The otter river survey measured forty two habitats across the northern valley during spring, and it
found that the animals had returned to most of the streams they were missing from ten years earlier.</p>
<p>Volunteers walked every bank twice, wrote down each track they saw and sent the notes to the local
museum, where <a href="/data">the data</a> is kept. <img src="/map.png" alt="Map"></p>
<p class="promo">Buy a mug</p></article><footer>Footer words</footer></body></html>"""

SDK_DEFAULTS = {
    "onlyMainContent": True,
    "mobile": False,
    "removeBase64Images": True,
    "fastMode": False,
    "blockAds": True,
    "maxAge": 14400000,
    "storeInCache": True,
    "origin": "python-sdk@4.63.0",
}


@pytest.fixture
def page(monkeypatch):
    """Serve a canned page to the real scrape pipeline and record the fetch arguments."""
    state = SimpleNamespace(html=PAGE, status=200, error=None, kwargs=None)

    async def fetch(url, **kwargs):
        state.kwargs = kwargs
        if state.error:
            raise state.error
        return FetchResult(state.html, state.status, url, resp_headers={"Content-Type": "text/html"})

    async def nothing(*_args, **_kwargs):
        return None

    async def allowed(_url):
        return True

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monkeypatch.setattr("pawgrab.engine.robots.is_allowed", allowed)
    monkeypatch.setattr("pawgrab.utils.rate_limiter.wait_for_slot", nothing)
    monkeypatch.setattr(compat, "is_allowed", allowed)
    monkeypatch.setattr(compat, "try_browser_pool", nothing)
    monkeypatch.setattr(compat, "try_proxy_pool", nothing)
    return state


@pytest.fixture
def queue(monkeypatch, fake_redis):
    """In-memory job store plus a queue that records what was enqueued."""
    jobs = []

    class Pool:
        async def enqueue_job(self, *args, **kwargs):
            jobs.append((args, kwargs))

    async def pool():
        return Pool()

    async def ttl(_key):
        return 3600

    fake_redis.ttl = ttl
    monkeypatch.setattr("pawgrab.api.crawl.get_arq_pool", pool)
    monkeypatch.setattr("pawgrab.api.batch.get_arq_pool", pool)
    return jobs


def _result(url, **extra):
    return {"success": True, "url": url, "markdown": f"text of {url}", "metadata": {"title": "T", "url": url, "status_code": 200}, **extra}


async def _scrape(client, **body):
    return await client.post("/v2/scrape", json={"url": "https://example.com/otters", **body})


async def test_scrape_returns_a_firecrawl_document(client, page):
    resp = await _scrape(client, **SDK_DEFAULTS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert "forty two habitats" in data["markdown"]
    assert "html" not in data and "rawHtml" not in data
    meta = data["metadata"]
    assert meta["sourceURL"] == meta["url"] == "https://example.com/otters"
    assert (meta["statusCode"], meta["title"], meta["language"], meta["ogTitle"]) == (200, "Otter survey", "en", "OG otter")
    assert meta["favicon"] == "https://example.com/fav.ico"
    assert meta["contentType"] == "text/html"


async def test_scrape_returns_only_requested_formats(client, page):
    resp = await _scrape(client, formats=["html", "rawHtml", {"type": "links", "includeText": True}, "images"])
    data = resp.json()["data"]
    assert "markdown" not in data
    assert "<nav>" in data["rawHtml"]
    assert data["links"] == ["https://example.com/about", "https://example.com/data"]
    assert {"url": "https://example.com/data", "text": "the data"} in data["linksWithText"]
    assert data["images"] == ["https://example.com/map.png"]


async def test_scrape_tag_options(client, page):
    full = (await _scrape(client, onlyMainContent=False)).json()["data"]["markdown"]
    assert "Footer words" in full
    trimmed = (await _scrape(client, onlyMainContent=False, excludeTags=["footer", ".promo"])).json()["data"]["markdown"]
    assert "Footer words" not in trimmed and "Buy a mug" not in trimmed and "forty two" in trimmed
    only = (await _scrape(client, includeTags=[".promo"])).json()["data"]["markdown"]
    assert only.strip() == "Buy a mug"


async def test_error_page_is_a_document_with_its_status(client, page):
    page.status = 404
    body = (await _scrape(client)).json()
    assert body["success"] is True
    assert body["data"]["metadata"]["statusCode"] == 404
    assert body["data"]["metadata"]["error"] == "Not Found"


@pytest.mark.parametrize(
    ("option", "name"),
    [
        ({"mobile": True}, "mobile"),
        ({"location": {"country": "DE"}}, "location"),
        ({"zeroDataRetention": True}, "zeroDataRetention"),
        ({"redactPII": True}, "redactPII"),
        ({"parsers": []}, "parsers"),
        ({"formats": ["branding"]}, "branding"),
        ({"formats": ["changeTracking"]}, "changeTracking"),
        ({"formats": [{"type": "screenshot", "quality": 50}]}, "quality"),
        ({"actions": [{"type": "screenshot"}]}, "screenshot"),
        ({"actions": [{"type": "click", "selector": "a", "all": True}]}, "all"),
        ({"actions": [{"type": "scroll", "direction": "left"}]}, "directions"),
        ({"notAnOption": 1}, "notAnOption"),
    ],
)
async def test_unsupported_scrape_options_are_rejected(client, page, option, name):
    resp = await _scrape(client, **option)
    assert resp.status_code == 400
    body = resp.json()
    assert (body["success"], body["code"]) == (False, "BAD_REQUEST")
    assert name in body["error"]
    assert page.kwargs is None


async def test_llm_formats_need_a_provider(client, page, monkeypatch):
    monkeypatch.setattr(compat, "_llm_configured", lambda: False)
    resp = await _scrape(client, formats=[{"type": "json", "prompt": "count"}])
    assert (resp.status_code, resp.json()["code"]) == (400, "LLM_NOT_CONFIGURED")


async def test_json_format_uses_the_native_provider(client, page, monkeypatch):
    seen = {}

    class Provider:
        async def extract(self, text, prompt, hint, json_schema=None):
            seen.update(text=text, prompt=prompt, schema=json_schema)
            return {"count": 42}

    monkeypatch.setattr(compat, "_llm_configured", lambda: True)
    monkeypatch.setattr("pawgrab.ai.extractor.get_provider", Provider)
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    resp = await _scrape(client, formats=[{"type": "json", "prompt": "count", "schema": schema}])
    assert resp.json()["data"]["json"] == {"count": 42}
    assert "forty two" in seen["text"]
    assert seen["schema"]["required"] == ["count"] and seen["schema"]["additionalProperties"] is False


async def test_options_that_cannot_be_honoured_in_full_warn(client, page):
    warning = (await _scrape(client, proxy="stealth", timeout=300000)).json()["data"]["warning"]
    assert "tier was ignored" in warning and "capped" in warning and "without JavaScript" in warning


async def test_browser_features_without_a_browser_fail(client, page):
    resp = await _scrape(client, formats=["screenshot"])
    assert (resp.status_code, resp.json()["success"]) == (503, False)


async def test_actions_reach_the_browser(client, page, monkeypatch):
    async def pool():
        return object()

    monkeypatch.setattr(compat, "try_browser_pool", pool)
    resp = await _scrape(client, waitFor=100, actions=[{"type": "click", "selector": "#q"}, {"type": "write", "text": "it's"}, {"type": "press", "key": "Enter"}])
    assert resp.status_code == 200
    kinds = [a.type.value for a in page.kwargs["actions"]]
    assert kinds[0] == "wait" and kinds[1] == "click" and kinds[-1] == "press_key"
    assert '"it\'s"' in page.kwargs["actions"][2].text


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (TimeoutError(), 408, "SCRAPE_TIMEOUT"),
        (RuntimeError("curl: (6) Could not resolve host: x"), 200, "SCRAPE_DNS_RESOLUTION_ERROR"),
        (RuntimeError("SSL certificate problem"), 500, "SCRAPE_SSL_ERROR"),
        (RuntimeError("boom"), 500, "SCRAPE_ALL_ENGINES_FAILED"),
        (PermissionError(), 403, "robots_blocked"),
    ],
)
async def test_fetch_failures_use_firecrawl_errors(client, page, error, status, code):
    page.error = error
    resp = await _scrape(client)
    body = resp.json()
    assert (resp.status_code, body["success"], body["code"]) == (status, False, code)
    assert "boom" not in body["error"]


@pytest.mark.parametrize("path", ["scrape", "crawl", "map"])
@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://169.254.169.254/latest", "http://localhost:6379"])
async def test_private_addresses_are_refused(client, page, queue, path, url):
    resp = await client.post(f"/v2/{path}", json={"url": url})
    assert resp.status_code == 400
    assert "private" in resp.json()["error"]
    assert not queue and page.kwargs is None


async def test_batch_drops_or_rejects_private_and_invalid_urls(client, page, queue):
    urls = ["https://example.com/a", "http://10.0.0.1/", "http://"]
    body = (await client.post("/v2/batch/scrape", json={"urls": urls})).json()
    assert body["invalidURLs"] == urls[1:]
    assert queue[0][1].get("urls_json", queue[0][0]) and "10.0.0.1" not in str(queue)
    resp = await client.post("/v2/batch/scrape", json={"urls": urls, "ignoreInvalidURLs": False})
    assert resp.status_code == 400
    assert len(queue) == 1


async def test_crawl_lifecycle_and_pagination(client, page, queue):
    start = await client.post("/v2/crawl", json={"url": "https://example.com/docs/", "limit": 5, "origin": "sdk"})
    assert start.status_code == 200
    job_id = start.json()["id"]
    assert start.json()["url"] == f"http://test/v2/crawl/{job_id}"
    assert queue[0][0][0] == "crawl_job"

    body = (await client.get(f"/v2/crawl/{job_id}")).json()
    assert (body["status"], body["completed"], body["data"]) == ("scraping", 0, [])
    assert body["next"].endswith("?skip=0")
    assert "sitemap" in body["warning"]

    for i in range(5):
        await manager.append_result("crawl", job_id, _result(f"https://example.com/docs/{i}"))
    await manager.append_result("crawl", job_id, {"success": False, "url": "https://example.com/bad", "error": "HTTP 500"})
    await manager.update_job("crawl", job_id, status=CrawlStatus.COMPLETED, pages_scraped=5)

    seen, url = [], f"/v2/crawl/{job_id}?limit=2"
    while url:
        body = (await client.get(url)).json()
        seen += [d["metadata"]["sourceURL"][-1] for d in body["data"]]
        url = body.get("next")
    assert seen == list("01234")
    assert (body["status"], body["total"]) == ("completed", 5)
    assert body["expiresAt"].endswith("Z")

    odd = (await client.get(f"/v2/crawl/{job_id}?skip=1&limit=3")).json()
    assert [d["metadata"]["sourceURL"][-1] for d in odd["data"]] == list("123")

    errors = (await client.get(f"/v2/crawl/{job_id}/errors")).json()
    assert [(e["url"], e["error"]) for e in errors["errors"]] == [("https://example.com/bad", "HTTP 500")]

    assert (await client.delete(f"/v2/crawl/{job_id}")).status_code == 409


async def test_crawl_cancel(client, page, queue):
    job_id = (await client.post("/v2/crawl", json={"url": "https://example.com"})).json()["id"]
    resp = await client.delete(f"/v2/crawl/{job_id}")
    assert (resp.status_code, resp.json()["status"]) == (200, "cancelled")
    assert (await client.get(f"/v2/crawl/{job_id}")).json()["status"] == "cancelled"
    assert (await client.delete("/v2/crawl/abcdefabcdef")).status_code == 404


async def test_batch_status_and_errors(client, page, queue):
    job_id = (await client.post("/v2/batch/scrape", json={"urls": ["https://example.com/a", "https://example.com/b"], "formats": ["markdown"]})).json()["id"]
    await manager.append_result("batch", job_id, _result("https://example.com/a"))
    await manager.append_result("batch", job_id, {"success": False, "url": "https://example.com/b", "error": "URL blocked by robots.txt: https://example.com/b"})
    await manager.update_job("batch", job_id, status=CrawlStatus.COMPLETED, urls_scraped=2)
    body = (await client.get(f"/v2/batch/scrape/{job_id}")).json()
    assert (body["status"], body["total"], len(body["data"])) == ("completed", 2, 1)
    assert "next" not in body
    errors = (await client.get(f"/v2/batch/scrape/{job_id}/errors")).json()
    assert errors == {"errors": [], "robotsBlocked": ["https://example.com/b"]}


@pytest.mark.parametrize(
    "option",
    [
        {"webhook": "https://example.com/hook"},
        {"prompt": "only the blog"},
        {"allowExternalLinks": True},
        {"allowSubdomains": True},
        {"ignoreRobotsTxt": True},
        {"sitemap": "only"},
        {"limit": 10000},
        {"includePaths": ["("]},
        {"scrapeOptions": {"formats": ["links"]}},
        {"scrapeOptions": {"onlyMainContent": False}},
        {"scrapeOptions": {"headers": {"Cookie": "a=b"}}},
    ],
)
async def test_unsupported_crawl_options_are_rejected(client, page, queue, option):
    resp = await client.post("/v2/crawl", json={"url": "https://example.com", **option})
    assert (resp.status_code, resp.json()["code"]) == (400, "BAD_REQUEST")
    assert not queue


def test_crawl_scope_matches_firecrawl():
    def patterns(**kwargs):
        return compat._native_crawl(CrawlRequest(**kwargs))[0].include_path_patterns

    assert patterns(url="https://example.com") is None
    assert patterns(url="https://example.com/docs/") == ["^/docs(?:/|$)"]
    assert patterns(url="https://example.com/docs/", crawlEntireDomain=True) is None
    assert patterns(url="https://example.com/docs/index.html") == ["^/docs/"]
    assert patterns(url="https://example.com/docs", includePaths=["v2"]) == ["(?=^/docs(?:/|$))(?=.*(?:v2))"]


async def test_queue_down_is_a_firecrawl_error(client, page, monkeypatch):
    async def down():
        raise ConnectionError("refused")

    monkeypatch.setattr(manager, "get_redis", down)
    for resp in (await client.post("/v2/crawl", json={"url": "https://example.com"}), await client.get("/v2/crawl/abcdefabcdef")):
        assert (resp.status_code, resp.json()["success"]) == (503, False)


async def test_job_status_requires_the_api_key(client, queue, monkeypatch):
    monkeypatch.setattr("pawgrab.main.settings.api_key", "k")
    async with AsyncClient(transport=ASGITransport(app=APIKeyMiddleware(app)), base_url="http://test") as guarded:
        for method, path in [("GET", "crawl/abcdefabcdef"), ("DELETE", "crawl/abcdefabcdef"), ("GET", "batch/scrape/abcdefabcdef"), ("POST", "scrape")]:
            assert (await guarded.request(method, f"/v2/{path}")).status_code == 401
        resp = await guarded.get("/v2/crawl/abcdefabcdef", headers={"Authorization": "Bearer k"})
        assert resp.status_code == 404


async def test_sdk_idempotency_header_replays(client, page, queue, fake_redis):
    async def set_nx(key, value, ex=None, nx=False):
        if nx and key in fake_redis.data:
            return None
        fake_redis.data[key] = value
        return True

    fake_redis.set = set_nx
    send = {"json": {"urls": ["https://example.com/a"]}, "headers": {"x-idempotency-key": "k1"}}
    first, second = await client.post("/v2/batch/scrape", **send), await client.post("/v2/batch/scrape", **send)
    assert first.json()["id"] == second.json()["id"]
    assert len(queue) == 1


async def test_map(client, monkeypatch):
    async def site(req):
        urls = ["https://example.com/docs", "https://example.com/docs/a?x=1", "https://example.com/docs/a", "https://example.com/blog", "https://evil.com/docs/"]
        return SimpleNamespace(urls=urls, source="sitemap")

    monkeypatch.setattr(compat, "map_site", site)
    body = (await client.post("/v2/map", json={"url": "https://example.com/docs", "sitemap": "include"})).json()
    assert body["links"] == [{"url": "https://example.com/docs"}, {"url": "https://example.com/docs/a"}]
    body = (await client.post("/v2/map", json={"url": "https://example.com/docs", "ignoreQueryParameters": False, "limit": 2})).json()
    assert body["links"][1] == {"url": "https://example.com/docs/a?x=1"}
    assert (await client.post("/v2/map", json={"url": "https://example.com", "sitemap": "skip"})).status_code == 400


async def test_search(client, page, monkeypatch):
    async def results(req):
        found = [{"title": "A", "link": "https://example.com/a", "snippet": "about a"}] if req.page == 1 else []
        return SimpleNamespace(search_results=found)

    monkeypatch.setattr(compat, "native_search", results)
    body = (await client.post("/v2/search", json={"query": "otters", "limit": 5, "timeout": 300000, "sources": ["web"]})).json()
    assert body["data"]["web"] == [{"title": "A", "url": "https://example.com/a", "position": 1, "description": "about a"}]
    assert "Fewer results" in body["warning"]
    body = (await client.post("/v2/search", json={"query": "otters", "limit": 1, "scrapeOptions": {"formats": ["markdown"]}})).json()
    assert "forty two" in body["data"]["web"][0]["markdown"]
    assert (await client.post("/v2/search", json={"query": "x", "location": "Germany"})).status_code == 400


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "extract"), ("GET", "team/credit-usage"), ("GET", "crawl/active"), ("POST", "crawl/params-preview"), ("POST", "parse")],
)
async def test_other_firecrawl_endpoints_say_so(client, method, path):
    resp = await client.request(method, f"/v2/{path}")
    assert (resp.status_code, resp.json()["code"]) == (501, "NOT_IMPLEMENTED")


async def test_native_routes_keep_their_own_errors(client):
    resp = await client.post("/scrape", json={"url": "not-valid"})
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"
    assert not any(p.startswith("/v2") for p in (await client.get("/openapi.json")).json()["paths"])


def test_sdk_defaults_do_not_block_jobs():
    assert ScrapeOptions(**{k: v for k, v in SDK_DEFAULTS.items() if k != "origin"}).job_blockers() == []


def test_url_without_scheme_becomes_http():
    assert ScrapeRequest(url="example.com").url == "http://example.com"


async def test_options_without_effect_are_reported(client, page, queue):
    warning = (await _scrape(client, blockAds=False, fastMode=True, storeInCache=False)).json()["data"]["warning"]
    assert "blockAds" in warning and "fastMode" in warning and "storeInCache" in warning
    job_id = (await client.post("/v2/batch/scrape", json={"urls": ["https://example.com/a"], "proxy": "stealth", "timeout": 5000})).json()["id"]
    warning = (await client.get(f"/v2/batch/scrape/{job_id}")).json()["warning"]
    assert "tier was ignored" in warning and "timeout" in warning


async def test_search_checks_server_support_before_searching(client, page, monkeypatch):
    async def fail(_req):
        raise AssertionError("searched")

    monkeypatch.setattr(compat, "native_search", fail)
    monkeypatch.setattr(compat, "_llm_configured", lambda: False)
    resp = await client.post("/v2/search", json={"query": "x", "scrapeOptions": {"formats": ["summary"]}})
    assert (resp.status_code, resp.json()["code"]) == (400, "LLM_NOT_CONFIGURED")


async def test_started_job_is_returned_when_its_warnings_cannot_be_saved(client, page, queue, monkeypatch):
    real = manager.update_job

    async def update(prefix, job_id, **fields):
        if "compat_warnings" in fields:
            raise ConnectionError("blip")
        await real(prefix, job_id, **fields)

    monkeypatch.setattr(manager, "update_job", update)
    resp = await client.post("/v2/crawl", json={"url": "https://example.com"})
    assert resp.status_code == 200 and len(queue) == 1


def test_llm_configured_follows_the_provider_settings(monkeypatch):
    for name in ("openai_api_key", "anthropic_api_key", "gemini_api_key", "llm_fallback_provider"):
        monkeypatch.setattr(compat.settings, name, "")
    monkeypatch.setattr(compat.settings, "llm_provider", "openai")
    assert not compat._llm_configured()
    monkeypatch.setattr(compat.settings, "llm_fallback_provider", "ollama")
    assert compat._llm_configured()


async def _start_batch(client, count=2):
    urls = [f"https://example.com/{i}" for i in range(count)]
    return (await client.post("/v2/batch/scrape", json={"urls": urls, "formats": ["markdown"]})).json()["id"]


async def test_batch_cancel(client, page, queue):
    job_id = await _start_batch(client)
    resp = await client.delete(f"/v2/batch/scrape/{job_id}")
    assert (resp.status_code, resp.json()) == (200, {"success": True, "status": "cancelled"})
    assert (await client.get(f"/v2/batch/scrape/{job_id}")).json()["status"] == "cancelled"
    assert (await client.delete("/v2/batch/scrape/abcdefabcdef")).status_code == 404
    done = await _start_batch(client)
    await manager.update_job("batch", done, status=CrawlStatus.COMPLETED)
    assert (await client.delete(f"/v2/batch/scrape/{done}")).status_code == 409


def _guarded_app(monkeypatch, rpm=600):
    monkeypatch.setattr(settings, "api_key", "k")
    monkeypatch.setattr(settings, "api_rate_limit_rpm", rpm)
    return create_app()


def _refusal(client, path, **offer):
    """What a refused watcher is told, checking that it gets nothing else."""
    with client.websocket_connect(path, **offer) as ws:
        error, last = ws.receive_json(), ws.receive_json()
        assert error["type"] == "error" and (last["data"]["status"], last["data"]["data"]) == ("failed", [])
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1008
    return error["error"]


@pytest.mark.parametrize("offer", [{}, {"subprotocols": ["wrong"]}, {"headers": {"Authorization": "Bearer wrong"}}])
@pytest.mark.parametrize("path", ["/v2/crawl/abcdefabcdef", "/v2/batch/scrape/abcdefabcdef", "/anything"])
def test_websocket_needs_the_api_key(monkeypatch, fake_redis, offer, path):
    with TestClient(_guarded_app(monkeypatch)) as c:
        assert "API key" in _refusal(c, path, **offer)


def test_websocket_key_guessing_is_rate_limited(monkeypatch, fake_redis):
    with TestClient(_guarded_app(monkeypatch, rpm=2)) as c:
        for guess in ("a", "b"):
            _refusal(c, "/v2/crawl/abcdefabcdef", subprotocols=[guess])
        with c.websocket_connect("/v2/crawl/abcdefabcdef", subprotocols=["k"]) as ws, pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1013


@pytest.mark.parametrize(("job_id", "message"), [("abcdefabcdef", "Job not found"), ("nope", "Invalid job ID")])
def test_websocket_for_an_unknown_job_is_refused(monkeypatch, fake_redis, job_id, message):
    with TestClient(_guarded_app(monkeypatch)) as c:
        assert _refusal(c, f"/v2/crawl/{job_id}", subprotocols=["k"]) == message


def test_websocket_without_redis_leaves_the_sdk_to_poll(monkeypatch):
    with TestClient(_guarded_app(monkeypatch)) as c:
        with c.websocket_connect("/v2/crawl/abcdefabcdef", subprotocols=["k"]) as ws, pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1011


@pytest.mark.parametrize("prefix", ["crawl", "batch"])
@pytest.mark.parametrize("offer", [{"subprotocols": ["k"]}, {"headers": {"Authorization": "Bearer k"}}])
def test_websocket_streams_documents_then_the_whole_job(monkeypatch, fake_redis, prefix, offer):
    monkeypatch.setattr(compat, "_WATCH_POLL_S", 0.01)
    create = manager.create_job("https://example.com", 5, 1, ["markdown"]) if prefix == "crawl" else manager.create_batch_job(["https://example.com/0"] * 3, ["markdown"])
    with TestClient(_guarded_app(monkeypatch)) as c:
        job_id = c.portal.call(_awaited, create)
        c.portal.call(manager.append_result, prefix, job_id, _result("https://example.com/0"))
        path = f"/v2/{'crawl' if prefix == 'crawl' else 'batch/scrape'}/{job_id}"
        with c.websocket_connect(path, **offer) as ws:
            assert ws.accepted_subprotocol == offer.get("subprotocols", [None])[0]
            first = ws.receive_json()
            assert first["type"] == "catchup" and first["data"]["status"] == "scraping" and "next" not in first["data"]
            assert [d["metadata"]["sourceURL"] for d in first["data"]["data"]] == ["https://example.com/0"]
            c.portal.call(manager.append_result, prefix, job_id, _result("https://example.com/1"))
            second = ws.receive_json()
            assert second["type"] == "document" and second["data"]["metadata"]["sourceURL"] == "https://example.com/1"
            c.portal.call(manager.append_result, prefix, job_id, {"success": False, "url": "https://example.com/2", "error": "down"})
            c.portal.call(_finish, prefix, job_id)
            last = ws.receive_json()
            assert last["type"] == "catchup" and last["data"]["status"] == "completed" and len(last["data"]["data"]) == 2
            assert ws.receive_json() == {"type": "done"}
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 1000


async def _awaited(coro):
    return await coro


async def _finish(prefix, job_id):
    await manager.update_job(prefix, job_id, status=CrawlStatus.COMPLETED)


def test_websocket_stops_when_the_client_leaves(monkeypatch, fake_redis):
    monkeypatch.setattr(compat, "_WATCH_POLL_S", 0.01)
    with TestClient(app) as c:
        job_id = c.portal.call(_awaited, manager.create_job("https://example.com", 5, 1, ["markdown"]))
        with c.websocket_connect(f"/v2/crawl/{job_id}") as ws:
            ws.receive_json()
        reads = []
        monkeypatch.setattr(manager, "get_job", lambda *a, **k: reads.append(a))
        c.portal.call(asyncio.sleep, 0.05)
    assert not reads


async def test_json_format_is_counted_as_extraction(client, page, monkeypatch):
    class Provider:
        async def extract(self, *args, **kwargs):
            return {"title": "Otter"}

    monkeypatch.setattr(compat, "_llm_configured", lambda: True)
    monkeypatch.setattr("pawgrab.ai.extractor.get_provider", Provider)
    before = metrics.extract_total.value, metrics.extract_success.value
    resp = await _scrape(client, formats=[{"type": "json", "prompt": "title"}])
    assert resp.json()["data"]["json"] == {"title": "Otter"}
    assert (metrics.extract_total.value, metrics.extract_success.value) == (before[0] + 1, before[1] + 1)
