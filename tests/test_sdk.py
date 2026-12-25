import dataclasses
import inspect
import json
import re
import sys
import typing
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from pawgrab.ai.output import schema_error
from pawgrab.config import settings
from pawgrab.engine.fetcher import FetchResult
from pawgrab.main import app, create_app
from pawgrab.queue import manager, worker
from tests.test_agent import ScriptedProvider
from tests.test_monitors import MonitorRedis

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from pawgrab_sdk import AgentOptions, AnswerOptions, CrawlOptions, ParseOptions, PawgrabClient, PawgrabError, ScrapeOptions, SearchOptions, models, types  # noqa: E402

SPEC = json.loads((ROOT / "sdk" / "openapi.json").read_bytes())
SCHEMAS = SPEC["components"]["schemas"]
OUTPUTS = {"links": True, "images": True, "emails": True, "phone_numbers": True, "page_metadata": True, "include_links": False, "include_images": False}
RULES = {"title": "h1", "rows": {"selector": "li", "multiple": True, "rules": {"url": "a@href", "price": {"selector": "b", "type": "number"}}}}
RENDER = {
    "viewport": {"width": 1280, "height": 800},
    "color_scheme": "dark",
    "wait_until": "load",
    "wait_for_selector": "#results",
    "block_popups": True,
    "block_ads": True,
    "screenshot": True,
    "screenshot_options": {"clip": {"x": 0, "y": 0, "width": 600, "height": 400}, "format": "webp", "quality": 80, "settle_animations": True},
    "pdf": True,
    "pdf_options": {"format": "A4", "landscape": True},
    "network_urls": ["*/api/*"],
    "document": {"pages": "1-3", "ocr": "auto", "include_pages": True},
    "profile": "shop",
    "actions": [{"type": "click", "selector": "#more"}],
}
PAGE = {"type": "page", "url": "https://example.com", "ignore_patterns": ["[0-9]+"]}
CALLS = {
    "scrape": ("https://example.com", ScrapeOptions(**OUTPUTS, **RENDER, parse_rules=RULES, raw_html=True, raw_base64=True, image_dimensions=True)),
    "agent": ("goal", AgentOptions(urls=["https://example.com"], effort="low", only_urls=True, max_tokens=5000, max_seconds=60)),
    "search": ("q", SearchOptions(queries=["r"], vertical="news", from_date=date(2026, 1, 2), to_date="2026-02-01", sort="date", highlights=True, highlight_chars=500)),
    "crawl": (
        "https://example.com",
        CrawlOptions(
            prompt="the blog",
            scrape_options=ScrapeOptions(**RENDER, links=True, only_main_content=False),
            sitemap="include",
            ignore_query_parameters=True,
            dedupe_similar_urls=True,
            delay=0,
            max_concurrency=2,
            max_duration=60,
            webhook_url="https://example.com/hook",
            webhook_events=["page", "completed"],
            profile="shop",
            include_metadata=False,
        ),
        "retry-1",
    ),
    "get_crawl_status": ("abcdefabcdef",),
    "cancel_crawl": ("abcdefabcdef",),
    "batch_scrape": (["https://example.com"], ["text"], ScrapeOptions(**RENDER)),
    "batch_extract": (["https://example.com"], "p"),
    "get_batch_status": ("abcdefabcdef",),
    "get_batch_extract_status": ("abcdefabcdef",),
    "cancel_batch": ("abcdefabcdef",),
    "cancel_batch_extract": ("abcdefabcdef",),
    "create_session": (),
    "get_session": ("s",),
    "delete_session": ("s",),
    "create_schedule": ("https://example.com", "0 * * * *"),
    "list_schedules": (),
    "delete_schedule": ("s",),
    "health": (),
    "metrics": (),
    "map": ("https://example.com",),
    "parse": ("<h1>Hi</h1>", ParseOptions(**OUTPUTS, parse_rules=RULES, url="https://example.com", content_filter="bm25", content_filter_query="hi")),
    "answer": ("q", AnswerOptions(schema={"type": "object"}, urls=["https://example.com"], include_domains=["example.com"], time_range="week", region="uk-en", depth="deep")),
    "brand": ("example.com",),
    "styleguide": ("example.com",),
    "logo": ("example.com", "icon", "dark"),
    "product": ("https://example.com",),
    "list_sites": (),
    "extract_site": ("https://pypi.org/project/httpx/",),
    "paper": ("arxiv:1706.03762",),
    "related_papers": ("arxiv:1706.03762",),
    "create_monitor": ("Pricing", PAGE),
    "list_monitors": (),
    "get_monitor": ("abcdefabcdef", True),
    "update_monitor": ("abcdefabcdef",),
    "delete_monitor": ("abcdefabcdef",),
    "run_monitor": ("abcdefabcdef",),
    "list_monitor_runs": ("abcdefabcdef", 2, 10),
    "get_monitor_run": ("abcdefabcdef", "fedcba"),
    "list_monitor_changes": ("abcdefabcdef", 2, 10),
    "preview_crawl": ("https://example.com", "the blog"),
    "list_active_crawls": (10,),
    "get_crawl_errors": ("abcdefabcdef", 2, 10),
    "download_crawl": ("abcdefabcdef",),
    "get_batch_errors": ("abcdefabcdef", 2, 10),
    "download_batch": ("abcdefabcdef",),
    "get_batch_extract_errors": ("abcdefabcdef", 2, 10),
    "download_batch_extract": ("abcdefabcdef",),
    "parse_file": (b"a,b", "table.csv"),
    "parse_formats": (),
    "start_agent_job": ("goal", AgentOptions(only_urls=True, urls=["https://example.com"]), "https://example.com/hook", "retry-1"),
    "list_agent_jobs": (2, 10),
    "get_agent_job": ("abcdefabcdef",),
    "get_agent_job_trace": ("abcdefabcdef", 2, 10),
    "agent_job_events": ("abcdefabcdef", 3),
    "cancel_agent_job": ("abcdefabcdef",),
    "create_browser_session": (),
    "list_browser_sessions": (),
    "get_browser_session": ("abc",),
    "interact_browser_session": ("abc",),
    "screenshot_browser_session": ("abc",),
    "delete_browser_session": ("abc",),
    "list_profiles": (2, 10),
    "save_profile": ("shop",),
    "get_profile": ("shop",),
    "delete_profile": ("shop",),
    "create_key": ("ci",),
    "list_keys": (),
    "revoke_key": ("abc",),
    "list_activity": (),
    "queue_status": (),
    "list_webhook_deliveries": (),
    "get_webhook_delivery": ("abc",),
    "redeliver_webhook": ("abc",),
    "test_webhook": ("https://example.com/hook",),
    "read": ("example.com/a?b=1",),
    "search_text": ("a+b c",),
}
ASYNC_ONLY = {"create_session", "get_session", "delete_session", "create_schedule", "list_schedules", "delete_schedule", "health", "metrics"}
CALLS |= {f"{name}_sync": args for name, args in CALLS.items() if name not in ASYNC_ONLY}
NOT_IN_THE_SDK = {
    ("post", "/scrape/live"),
    ("post", "/scrape/{scrape_id}/interact"),
    ("get", "/scrape/{scrape_id}/live.png"),
    ("delete", "/scrape/{scrape_id}"),
    ("get", "/crawl"),
    ("get", "/crawl/{job_id}/stream"),
    ("put", "/session/{session_id}"),
    ("get", "/schedule/{schedule_id}"),
    ("post", "/feed"),
    ("post", "/github"),
    ("post", "/read"),
    ("post", "/reddit"),
    ("post", "/transcript"),
    ("post", "/index/search"),
    ("get", "/index/stats"),
    ("delete", "/index/{domain}"),
    ("get", "/proxy/pool"),
    ("post", "/proxy/pool"),
    ("get", "/proxy/pool/stats"),
    ("delete", "/proxy/pool/{proxy_url}"),
    ("get", "/dead-letters"),
    ("get", "/health/capabilities"),
    ("get", "/metrics"),
    ("get", "/metrics/browser-pool"),
    ("get", "/status"),
    ("get", "/usage"),
    ("get", "/usage/{client_key}"),
}
KEYWORDS = {
    "brand": {"timeout": 20_000, "cache_ttl": 0},
    "styleguide": {"timeout": 20_000, "cache_ttl": 0},
    "product": {"wait_for_js": False, "timeout": 20_000, "headers": {"Accept-Language": "de"}, "cookies": {"market": "de"}},
    "extract_site": {"parser": "pypi_package", "limit": 5},
    "paper": {"query": "attention", "limit": 3},
    "related_papers": {"mode": "citations", "query": "attention", "limit": 3},
    "create_monitor": {"schedule": {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}, "goal": "Price changes", "webhook_url": "https://example.com/hook"},
    "list_monitors": {"status": "active", "target_type": "page", "page": 2, "limit": 10},
    "update_monitor": {"name": "Plans", "target": PAGE, "schedule": {"interval_minutes": 60}, "goal": None, "status": "paused"},
    "batch_scrape": {"max_concurrency": 2, "webhook_url": "https://example.com/hook", "webhook_events": ["started"], "ignore_invalid_urls": True, "include_metadata": False},
    "map": {"sitemap": "only", "include_path_patterns": ["^/blog"], "exclude_path_patterns": ["/tag/"], "ignore_query_parameters": True, "include_metadata": True, "search": "x"},
    "parse_file": {"formats": ["markdown", "text"], "pages": "1-3", "ocr": "off", "include_pages": True, "only_main_content": False},
    "create_browser_session": {"url": "https://example.com", "profile": "shop", "save_profile": True, "ttl": 900, "idle_ttl": 120, "formats": ["text"], "timeout": 5000},
    "interact_browser_session": {"mode": "ai", "prompt": "log in", "actions": [{"type": "wait", "amount": 1}], "url": "https://example.com", "formats": ["text"], "timeout": 5000},
    "save_profile": {
        "cookies": [{"name": "sid", "value": "x", "domain": ".example.com", "path": "/", "expires": -1, "http_only": True, "secure": True, "same_site": "Lax"}],
        "local_storage": {"https://example.com": {"token": "y"}},
        "description": "logged in",
    },
    "create_key": {
        "scopes": ["scrape"],
        "allowed_domains": ["example.com"],
        "blocked_domains": ["a.example.com"],
        "rate_limit_rpm": 60,
        "max_concurrency": 2,
        "expires_in_days": 0.5,
    },
    "list_activity": {"key_id": "k", "endpoint": "/scrape", "host": "example.com", "status": 403, "errors_only": True, "tag": "nightly", "page": 2, "limit": 10},
    "list_webhook_deliveries": {"job_id": "abcdefabcdef", "status": "failed", "page": 2, "limit": 10},
    "read": {"format": "text", "selector": "main", "exclude": "nav", "main": False, "js": False, "timeout": 5000, "cache_ttl": 0, "session": "s"},
    "search_text": {"num": 3, "page": 2, "site": ["example.com", "example.org"], "time_range": "week", "region": "uk-en", "read": True},
}


REQUESTS = {
    "ScrapeOptions": ("ScrapeRequest", "url"),
    "ParseOptions": ("ParseRequest", "html"),
    "SearchOptions": ("SearchRequest", "query"),
    "AnswerOptions": ("AnswerRequest", "question"),
    "CrawlOptions": ("CrawlRequest", "url"),
    "AgentOptions": ("AgentRequest", "prompt"),
}


class Chunks(httpx.AsyncByteStream, httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def _client(handler):
    client = PawgrabClient("http://test", api_key="k")
    transport = httpx.MockTransport(handler)
    client._client = httpx.AsyncClient(base_url="http://test", headers=client._headers(), transport=transport)
    client._sync_client = httpx.Client(base_url="http://test", headers=client._headers(), transport=transport)
    return client


def test_every_method_is_covered():
    public = {n for n in vars(PawgrabClient) if not n.startswith("_")} - {"close", "wait_for_crawl", "wait_for_monitor_run", "wait_for_agent_job"}
    assert public == set(CALLS)


async def _call(name):
    """Call a method on a stand-in server.

    @return tuple - the request it sent and the route that takes it
    """
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/events"):
            return httpx.Response(200, text='event: completed\ndata: {"steps": 3}\n\n')
        return httpx.Response(200, json={"session_id": "s"}, headers={"X-Logo-Type": "icon", "X-Logo-Source": "link", "X-Logo-Background": "any"})

    result = getattr(_client(handler), name)(*CALLS[name], **KEYWORDS.get(name.removesuffix("_sync"), {}))
    if inspect.isawaitable(result):
        await result
    elif inspect.isasyncgen(result):
        assert [item async for item in result]
    elif inspect.isgenerator(result):
        assert list(result)
    method, path = seen[0].method.lower(), seen[0].url.raw_path.decode().partition("?")[0]
    matching = [p for p in SPEC["paths"] if method in SPEC["paths"][p] and re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", p), path)]
    return seen[0], (method, min(matching, key=lambda p: p.count("{")))


@pytest.mark.parametrize("name", CALLS)
async def test_method_sends_what_its_route_accepts(name):
    request, (method, path) = await _call(name)
    operation, body = SPEC["paths"][path][method], request.content
    assert set(request.url.params) <= {param["name"] for param in operation.get("parameters", []) if param["in"] == "query"}
    assert bool(body) == ("requestBody" in operation)
    if body:
        content_type = request.headers["content-type"].partition(";")[0]
        schema = operation["requestBody"]["content"][content_type]["schema"]
        fields = set(SCHEMAS[schema["$ref"].rpartition("/")[2]]["properties"])
        if content_type == "multipart/form-data":
            assert {name.decode() for name in re.findall(rb'form-data; name="(\w+)"', body)} == fields
            return
        assert schema_error(json.loads(body), {**schema, "components": SPEC["components"]}) is None
        assert set(json.loads(body)) <= fields


async def test_every_route_has_a_method():
    reached = {(await _call(name))[1] for name in CALLS}
    assert reached.isdisjoint(NOT_IN_THE_SDK)
    assert reached | NOT_IN_THE_SDK == {(method, path) for path, methods in SPEC["paths"].items() for method in methods}


def _typed_dicts():
    return {name: value for name, value in vars(types).items() if name in SCHEMAS and typing.is_typeddict(value)}


def _interfaces():
    """Property names of every TypeScript interface, inherited ones included."""
    source = "".join((ROOT / "sdk" / "typescript" / "src" / name).read_text() for name in ("index.ts", "types.ts"))
    found = re.findall(r"interface (\w+)(?: extends (\w+))?[^{]*\{\n(.*?)\n\}", source, re.S)
    own = {name: (parent, set(re.findall(r"^  (\w+)\??:", body, re.M))) for name, parent, body in found}

    def collect(name):
        parent, names = own[name]
        return names | (collect(parent) if parent in own else set())

    return {name: collect(name) for name in own}


def test_python_types_match_the_schema():
    found = _typed_dicts() | {"AgentResponse": types.AgentResult}
    assert len(found) > 80
    assert {name: set(value.__annotations__) for name, value in found.items()} == {name: set(SCHEMAS[name]["properties"]) for name in found}


def test_typescript_types_match_the_schema():
    found = _interfaces()
    assert set(_typed_dicts()) | {"ParseResponse"} <= set(found)
    for name in set(found) & set(SCHEMAS) - {"ScrapeOptions"}:
        assert found[name] == set(SCHEMAS[name]["properties"]), name
    for options, (request, required) in REQUESTS.items():
        assert found[options] | {required} == set(SCHEMAS[request]["properties"]), options


@pytest.mark.parametrize("options", [ScrapeOptions, ParseOptions, SearchOptions, AnswerOptions, CrawlOptions, AgentOptions])
def test_options_match_the_request(options):
    """An option left alone may be sent or not, so its default has to be the server's."""
    request, required = REQUESTS[options.__name__]
    properties = SCHEMAS[request]["properties"]
    assert {field.name for field in dataclasses.fields(options)} | {required} == set(properties)
    for name, value in options().to_dict().items():
        assert (value or None) == (properties[name].get("default") or None), name


@pytest.mark.parametrize("name", ["ScrapeResponse", "ParseResponse", "FileParseResponse", "AgentResponse"])
def test_response_objects_match_the_schema(name):
    assert {field.name for field in dataclasses.fields(getattr(models, name))} - {"raw"} == set(SCHEMAS[name]["properties"])


async def test_job_options_leave_the_rest_to_the_server():
    """Sending a default would override the settings the server generates from prompt, or the job's own formats."""
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(202, json={"job_id": "j", "status": "queued", "url": "u", "settings": {"max_depth": 2}})

    client = _client(handler)
    job = await client.crawl("https://example.com", CrawlOptions(prompt="blog", formats=["text"], scrape_options=ScrapeOptions(links=True)))
    client.crawl_sync("https://example.com", CrawlOptions(ignore_query_parameters=False, scrape_options=ScrapeOptions(formats=["html"])))
    client.batch_scrape_sync(["https://example.com"], scrape_options=ScrapeOptions(wait_for_js=False))
    assert job.settings == {"max_depth": 2}
    assert sent == [
        {"url": "https://example.com", "prompt": "blog", "formats": ["text"], "scrape_options": {"links": True}},
        {"url": "https://example.com", "formats": ["markdown"], "ignore_query_parameters": False, "scrape_options": {"formats": ["html"]}},
        {"urls": ["https://example.com"], "scrape_options": {"wait_for_js": False}},
    ]


async def test_wait_for_crawl_returns_every_page():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"job_id": "j", "status": "cancelled", "results": [{"n": page}], "page": page, "has_next": page < 3})

    status = await _client(handler).wait_for_crawl("abcdefabcdef", poll_interval=0)
    assert [r["n"] for r in status.results] == [1, 2, 3]


async def test_health_reports_an_unhealthy_server():
    """It answers 503 with the usual report, which says what is wrong."""
    report = {"status": "unhealthy", "checks": {"redis": "unavailable"}}
    assert await _client(lambda _: httpx.Response(503, json=report)).health() == report
    with pytest.raises(PawgrabError):
        await _client(lambda _: httpx.Response(503, text="no upstream")).health()


async def test_errors_carry_the_api_code():
    client = _client(lambda _: httpx.Response(503, json={"success": False, "error": "down", "code": "queue_unavailable"}))
    with pytest.raises(PawgrabError) as caught:
        await client.crawl("https://example.com")
    assert (caught.value.status_code, caught.value.code) == (503, "queue_unavailable")


async def test_long_requests_outwait_the_server():
    waits = []

    def handler(request):
        waits.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={})

    client = _client(handler)
    await client.answer("q")
    await client.answer("q", AnswerOptions(depth="deep"))
    client.answer_sync("q", AnswerOptions(timeout=300_000))
    client.brand_sync("example.com", timeout=5_000)
    await client.agent("goal", AgentOptions(max_seconds=600, timeout=10_000))
    await client.read("https://example.com", timeout=100_000)
    assert waits == [120, 180, 330, 120, 630, 130]


async def test_key_tags_and_idempotency_key_are_sent():
    seen = []

    def handler(request):
        seen.append(request.headers)
        return httpx.Response(200, json={})

    client = PawgrabClient("http://test", api_key="k", tags=["nightly", "team:a"])
    client._sync_client = httpx.Client(base_url="http://test", headers=client._headers(), transport=httpx.MockTransport(handler))
    client.start_agent_job_sync("goal", idempotency_key="retry-1")
    client.queue_status_sync()
    assert (seen[0]["authorization"], seen[0]["x-pawgrab-tags"], seen[0]["idempotency-key"]) == ("Bearer k", "nightly,team:a", "retry-1")
    assert "idempotency-key" not in seen[1]


async def test_downloads_split_only_on_newlines():
    """A page may hold other line separators, and a chunk may end inside a character."""
    rows = [{"text": "one\u2028two\x85three"}, {"text": "é" * 10}, {"text": "last"}]
    body = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows).encode()

    def handler(_):
        return httpx.Response(200, stream=Chunks([body[i : i + 3] for i in range(0, len(body), 3)]))

    assert [row async for row in _client(handler).download_crawl("abcdefabcdef")] == rows
    assert list(_client(handler).download_batch_sync("abcdefabcdef")) == rows
    refused = _client(lambda _: httpx.Response(404, json={"error": "no job", "code": "resource_not_found"}))
    with pytest.raises(PawgrabError, match="no job"):
        await anext(refused.download_crawl("abcdefabcdef"))
    with pytest.raises(PawgrabError, match="no job"):
        next(refused.agent_job_events_sync("abcdefabcdef"))


async def test_agent_events_continue_after_a_closed_stream(monkeypatch):
    monkeypatch.setattr("pawgrab_sdk.client._RECONNECT_S", 0)
    after = []

    def handler(request):
        after.append(request.headers["last-event-id"])
        if after[-1] == "0":
            return httpx.Response(200, text='id: 1\nevent: step\ndata: {"action": "fetch"}\n\n: heartbeat\n\n')
        return httpx.Response(200, text='id: 2\nevent: step\ndata: {"action": "finish"}\n\nevent: completed\ndata: {"steps": 2}\n\n')

    expected = [{"event": "step", "id": 1, "data": {"action": "fetch"}}, {"event": "step", "id": 2, "data": {"action": "finish"}}, {"event": "completed", "data": {"steps": 2}}]
    assert [event async for event in _client(handler).agent_job_events("abcdefabcdef")] == expected
    assert list(_client(handler).agent_job_events_sync("abcdefabcdef")) == expected
    assert after == ["0", "1"] * 2


async def test_logo_returns_the_image():
    headers = {"Content-Type": "image/svg+xml", "X-Logo-Type": "logo", "X-Logo-Source": "header image", "X-Logo-Background": "light"}
    logo = await _client(lambda _: httpx.Response(200, content=b"<svg/>", headers=headers)).logo("example.com")
    assert (logo.data, logo.content_type, logo.type, logo.source, logo.background) == (b"<svg/>", "image/svg+xml", "logo", "header image", "light")
    with pytest.raises(PawgrabError) as caught:
        _client(lambda _: httpx.Response(404, json={"error": "no logo", "code": "resource_not_found"})).logo_sync("example.com")
    assert caught.value.code == "resource_not_found"


@pytest.fixture
async def real():
    client = PawgrabClient("http://test")
    client._client = httpx.AsyncClient(base_url="http://test", headers=client._headers(), transport=httpx.ASGITransport(app=app))
    yield client
    await client.close()


async def test_parse_against_the_app(real):
    html = "<main><h1>Kites</h1><p>Write to <a href='mailto:hi@example.com'>us</a> or see <a href='/shop'>the shop</a>.</p></main>"
    page = await real.parse(html, ParseOptions(url="https://example.com", formats=[], links=True, emails=True, parse_rules={"title": "h1", "shop": "a[href^='/']@href"}))
    assert page.success and page.markdown is None
    assert page.parsed == {"title": "Kites", "shop": "https://example.com/shop"}
    assert page.emails == ["hi@example.com"]
    assert page.links == page.raw["links"] and page.links[0]["internal"]


async def test_monitors_against_the_app(real, monkeypatch):
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=MonitorRedis()))
    monkeypatch.setattr("pawgrab.api.monitors.get_arq_pool", AsyncMock())
    created = await real.create_monitor("Pricing", PAGE, goal="Price changes")
    monitor_id, run_id = created["monitor_id"], created["active_run_id"]
    assert set(created) == set(types.MonitorInfo.__annotations__)
    assert [m["monitor_id"] for m in (await real.list_monitors(status="active", target_type="page"))["monitors"]] == [monitor_id]
    assert (await real.run_monitor(monitor_id))["run_id"] == run_id
    assert (await real.get_monitor_run(monitor_id, run_id))["status"] == "queued"
    with pytest.raises(TimeoutError):
        await real.wait_for_monitor_run(monitor_id, run_id, poll_interval=0.01, timeout=0.05)
    paused = await real.update_monitor(monitor_id, status="paused", goal=None)
    assert (paused["status"], paused["goal"], paused["name"]) == ("paused", None, "Pricing")
    assert (await real.list_monitor_runs(monitor_id))["total"] == 1
    assert (await real.list_monitor_changes(monitor_id))["changes"] == []
    assert (await real.get_monitor(monitor_id, include_snapshot=True))["snapshot"] is None
    assert (await real.delete_monitor(monitor_id))["success"]
    with pytest.raises(PawgrabError) as caught:
        await real.get_monitor(monitor_id)
    assert caught.value.status_code == 404


async def test_agent_jobs_against_the_app(real, fake_redis, monkeypatch):
    queue = AsyncMock()
    finish = {"action": "finish", "reason": "done", "data": {"price": 10}}
    monkeypatch.setattr("pawgrab.api.agent_jobs.get_arq_pool", AsyncMock(return_value=queue))
    monkeypatch.setattr("pawgrab.ai.agent._fetch_markdown", AsyncMock(return_value="Plan costs 10 dollars"))
    monkeypatch.setattr("pawgrab.ai.extractor.get_provider", lambda: ScriptedProvider([finish]))
    job_id = (await real.start_agent_job("find the price", AgentOptions(urls=["https://example.com/"], only_urls=True)))["job_id"]
    await worker.agent_job({}, *queue.enqueue_job.call_args.args[1:])
    events = [event async for event in real.agent_job_events(job_id)]
    assert [event["event"] for event in events] == ["step", "step", "completed"]
    assert [event["event"] async for event in real.agent_job_events(job_id, last_event_id=1)] == ["step", "completed"]
    job = await real.wait_for_agent_job(job_id)
    assert set(job) == set(types.AgentJobStatus.__annotations__)
    assert job["result"]["data"] == {"price": 10}
    assert (await real.get_agent_job_trace(job_id, limit=1))["has_next"]
    assert (await real.list_agent_jobs())["total"] == 1


async def test_files_and_text_shortcuts_against_the_app(real, tmp_path, monkeypatch):
    fetch = AsyncMock(side_effect=lambda url, **_: FetchResult(f"<article><h1>Kites</h1><p>{'ordinary words ' * 60}</p></article>", 200, url))
    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    found = {"results": [{"position": 1, "title": "Kites", "link": "https://a.com/1", "snippet": "One"}], "page": 1}
    search = AsyncMock(return_value=found | dict.fromkeys(("answers", "infoboxes", "suggestions", "corrections", "unresponsive_engines", "timings"), []))
    monkeypatch.setattr("pawgrab.api.search.run_search", search)
    table = tmp_path / "table.csv"
    table.write_text("a,b\n1,2\n")
    page = await real.parse_file(table, formats=["markdown", "json"], ocr="off")
    assert (page.document["format"], page.document["filename"]) == ("csv", "table.csv")
    assert page.markdown and page.json_data
    with pytest.raises(PawgrabError) as caught:
        await real.parse_file(b"\0\1\2\3" * 50, "x.bin")
    assert (caught.value.status_code, caught.value.code) == (415, "unsupported_document")
    assert "ordinary words" in await real.read("example.com/a?b=1&c=%2F", format="text")
    assert fetch.call_args.args[0] == "https://example.com/a?b=1&c=%2F"
    assert "https://a.com/1" in await real.search_text("a/b ?&c", num=2, site=["a.com", "b.com"])


async def test_keys_and_profiles_against_the_app(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "admin-secret")
    transport = httpx.ASGITransport(app=create_app())

    def connect(api_key):
        client = PawgrabClient("http://test", api_key=api_key)
        client._client = httpx.AsyncClient(base_url="http://test", headers=client._headers(), transport=transport)
        return client

    admin = connect("admin-secret")
    key = await admin.create_key("ci", scopes=["scrape"], allowed_domains=["example.com"], expires_in_days=0.5)
    assert set(key) == set(types.CreateKeyResponse.__annotations__)
    assert [k["id"] for k in (await admin.list_keys())["keys"]] == [key["id"]]
    saved = await admin.save_profile("shop", cookies=[{"name": "sid", "value": "x", "domain": "example.com"}])
    assert (saved["cookie_count"], saved["domains"]) == (1, ["example.com"])
    assert (await admin.list_profiles())["total"] == 1
    assert (await admin.delete_profile("shop"))["success"]
    limited = connect(key["key"])
    for refused, code in ((limited.scrape("https://other.test/"), "domain_not_allowed"), (limited.list_keys(), "insufficient_scope")):
        with pytest.raises(PawgrabError) as caught:
            await refused
        assert caught.value.code == code
    assert (await admin.revoke_key(key["id"]))["success"]
    with pytest.raises(PawgrabError) as caught:
        await limited.scrape("https://example.com/")
    assert caught.value.status_code == 401
