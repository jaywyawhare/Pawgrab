import base64
import json

import httpx
import pytest

from pawgrab.config import settings
from pawgrab.mcp import client
from pawgrab.mcp.bounds import bounded
from pawgrab.models.agent import AgentJobRequest
from pawgrab.models.answer import AnswerRequest
from pawgrab.models.batch import BatchScrapeRequest
from pawgrab.models.brand import BrandRequest, StyleguideRequest
from pawgrab.models.browser_session import CreateBrowserSessionRequest, SessionInteractRequest
from pawgrab.models.crawl import CrawlRequest
from pawgrab.models.map import MapRequest
from pawgrab.models.monitors import CreateMonitorRequest
from pawgrab.models.parse import ParseRequest
from pawgrab.models.product import ProductRequest
from pawgrab.models.scrape import ScrapeRequest, ScrapeResponse
from pawgrab.models.search import SearchRequest
from pawgrab.models.sites import SiteRequest

_REQUESTS = {
    "/scrape": ScrapeRequest,
    "/parse": ParseRequest,
    "/search": SearchRequest,
    "/answer": AnswerRequest,
    "/brand": BrandRequest,
    "/styleguide": StyleguideRequest,
    "/product": ProductRequest,
    "/extract/site": SiteRequest,
    "/monitors": CreateMonitorRequest,
    "/map": MapRequest,
    "/crawl": CrawlRequest,
    "/batch/scrape": BatchScrapeRequest,
    "/agent/jobs": AgentJobRequest,
    "/browser/sessions": CreateBrowserSessionRequest,
    "/browser/sessions/abc/interact": SessionInteractRequest,
}


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, raise_json=False, content=b""):
        self.status_code = status_code
        self.content = content
        self._payload = payload if payload is not None else {}
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    calls: list[dict] = []
    response: _FakeResponse = _FakeResponse()
    raise_exc: Exception | None = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, headers=None, json=None, files=None, data=None):
        upload = files and (files["file"][0], files["file"][1].read())
        _FakeClient.calls.append({"method": method, "url": url, "json": json, "headers": headers, "file": upload, "data": data})
        if _FakeClient.raise_exc is not None:
            raise _FakeClient.raise_exc
        return _FakeClient.response


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch):
    _FakeClient.calls = []
    _FakeClient.response = _FakeResponse(200, {"success": True})
    _FakeClient.raise_exc = None
    monkeypatch.setattr(client.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(settings, "mcp_api_url", "http://localhost:8000")
    monkeypatch.setattr(settings, "api_key", "")
    yield


async def test_scrape_posts_to_v1_scrape():
    _FakeClient.response = _FakeResponse(200, {"success": True, "markdown": "# Hi"})
    out = await client.scrape("https://example.com", formats=["markdown"], wait_for_js=True)
    call = _FakeClient.calls[-1]
    assert call["method"] == "POST"
    assert call["url"] == "http://localhost:8000/scrape"
    assert call["json"] == {"url": "https://example.com", "timeout": 30000, "formats": ["markdown"], "wait_for_js": True}
    assert out["markdown"] == "# Hi"


async def test_crawl_and_status_paths():
    _FakeClient.response = _FakeResponse(202, {"job_id": "abc"})
    await client.crawl("https://example.com", max_pages=5)
    assert _FakeClient.calls[-1]["url"] == "http://localhost:8000/crawl"
    assert _FakeClient.calls[-1]["json"] == {"url": "https://example.com", "max_pages": 5, "max_depth": 2}

    _FakeClient.response = _FakeResponse(200, {"status": "completed"})
    await client.crawl_status("abc")
    assert _FakeClient.calls[-1]["method"] == "GET"
    assert _FakeClient.calls[-1]["url"] == "http://localhost:8000/crawl/abc?page=1&limit=10"


async def test_agent_forwards_prompt_schema_effort():
    await client.agent("find pricing", urls=["https://e.com"], schema={"type": "object"}, effort="high")
    assert _FakeClient.calls[-1]["json"] == {
        "prompt": "find pricing",
        "effort": "high",
        "urls": ["https://e.com"],
        "schema": {"type": "object"},
    }


async def test_index_search_posts_to_v1_index_search():
    await client.index_search("docs", k=3)
    assert _FakeClient.calls[-1]["url"].endswith("/index/search")
    assert _FakeClient.calls[-1]["json"] == {"query": "docs", "k": 3}


async def test_auth_header_sent_when_api_key_set(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "secret")
    await client.scrape("https://example.com")
    assert _FakeClient.calls[-1]["headers"]["Authorization"] == "Bearer secret"


async def test_no_auth_header_without_api_key():
    await client.scrape("https://example.com")
    assert "Authorization" not in _FakeClient.calls[-1]["headers"]


async def test_transport_error_becomes_structured_error():
    _FakeClient.raise_exc = httpx.ConnectError("refused")
    out = await client.scrape("https://example.com")
    assert out["code"] == "api_unreachable"
    assert "refused" in out["error"]


async def test_http_error_status_gets_error_field():
    _FakeClient.response = _FakeResponse(503, {"success": False})
    out = await client.scrape("https://example.com")
    assert out["error"] == "HTTP 503"


async def test_non_json_response_is_handled():
    _FakeClient.response = _FakeResponse(200, raise_json=True)
    out = await client.scrape("https://example.com")
    assert out["code"] == "bad_response"


async def test_base_url_trailing_slash_normalized(monkeypatch):
    monkeypatch.setattr(settings, "mcp_api_url", "http://localhost:8000/")
    await client.map_site("https://example.com")
    assert _FakeClient.calls[-1]["url"] == "http://localhost:8000/map"


async def _call(name, arguments):
    """Call a tool as an MCP client would."""
    pytest.importorskip("mcp")
    from pawgrab.mcp.server import build_server

    result = await build_server().call_tool(name, arguments)
    return bool(getattr(result, "is_error", False)), getattr(result, "content", None) or (result[0] if isinstance(result, tuple) else result)


async def _call_tool(name, arguments):
    """Whether a tool call failed, and its text."""
    try:
        failed, content = await _call(name, arguments)
    except Exception as exc:
        return True, str(exc)
    return failed, content[0].text


async def test_server_registers_all_tools():
    pytest.importorskip("mcp")
    from pawgrab.mcp.server import build_server

    tools = await build_server().list_tools()
    assert {t.name for t in tools} == {
        "scrape",
        "parse",
        "parse_file",
        "screenshot",
        "search",
        "answer",
        "paper",
        "extract_site",
        "product",
        "brand",
        "map_site",
        "crawl",
        "crawl_status",
        "batch_scrape",
        "job_status",
        "cancel_job",
        "agent",
        "index_search",
        "browser_open",
        "browser_act",
        "browser_close",
        "create_monitor",
        "check_monitors",
        "control_monitor",
    }
    assert all(t.description for t in tools)


@pytest.mark.parametrize(
    ("tool", "arguments", "method", "path", "body"),
    [
        (
            "scrape",
            {"url": "https://a.com", "outputs": ["links", "emails"], "parse_rules": {"t": "h1"}, "include_links": False},
            "POST",
            "/scrape",
            {"url": "https://a.com", "timeout": 30000, "links": True, "emails": True, "parse_rules": {"t": "h1"}, "include_links": False},
        ),
        (
            "scrape",
            {"url": "https://a.com/x.pdf", "pages": "1-3", "wait_for_selector": "#p", "profile": "shop"},
            "POST",
            "/scrape",
            {"url": "https://a.com/x.pdf", "timeout": 30000, "document": {"pages": "1-3"}, "wait_for_selector": "#p", "profile": "shop"},
        ),
        (
            "map_site",
            {"url": "https://a.com", "exclude_paths": ["^/tag/"], "sitemap": "only", "details": True},
            "POST",
            "/map",
            {"url": "https://a.com", "limit": 100, "exclude_path_patterns": ["^/tag/"], "sitemap": "only", "include_metadata": True},
        ),
        (
            "crawl",
            {"url": "https://a.com", "include_paths": ["^/docs/"], "sitemap": "include", "ignore_query_parameters": True, "profile": "shop"},
            "POST",
            "/crawl",
            {
                "url": "https://a.com",
                "max_pages": 10,
                "max_depth": 2,
                "include_path_patterns": ["^/docs/"],
                "sitemap": "include",
                "ignore_query_parameters": True,
                "profile": "shop",
            },
        ),
        ("crawl_status", {"job_id": "abc", "failed_pages": True}, "GET", "/crawl/abc/errors?page=1&limit=10", None),
        (
            "batch_scrape",
            {"urls": ["https://a.com"], "profile": "shop"},
            "POST",
            "/batch/scrape",
            {"urls": ["https://a.com"], "scrape_options": {"profile": "shop"}, "ignore_invalid_urls": True},
        ),
        ("job_status", {"job_id": "abc", "kind": "batch", "limit": 5}, "GET", "/batch/abc?page=1&limit=5", None),
        ("job_status", {"job_id": "abc", "kind": "batch", "failed_pages": True}, "GET", "/batch/abc/errors?page=1&limit=10", None),
        ("job_status", {"job_id": "abc", "kind": "agent"}, "GET", "/agent/jobs/abc", None),
        ("cancel_job", {"job_id": "abc", "kind": "crawl"}, "DELETE", "/crawl/abc", None),
        ("cancel_job", {"job_id": "abc", "kind": "agent"}, "DELETE", "/agent/jobs/abc", None),
        (
            "agent",
            {"prompt": "p", "urls": ["https://a.com"], "only_urls": True, "background": True},
            "POST",
            "/agent/jobs",
            {"prompt": "p", "effort": "medium", "urls": ["https://a.com"], "only_urls": True},
        ),
        ("browser_open", {}, "POST", "/browser/sessions", {}),
        ("browser_open", {"profile": "shop", "save_profile": True}, "POST", "/browser/sessions", {"profile": "shop", "save_profile": True}),
        (
            "browser_act",
            {"session_id": "abc", "actions": [{"type": "click", "selector": "#go"}], "formats": ["html"]},
            "POST",
            "/browser/sessions/abc/interact",
            {"actions": [{"type": "click", "selector": "#go"}], "formats": ["html"]},
        ),
        ("browser_close", {"session_id": "a/b"}, "DELETE", "/browser/sessions/a%2Fb", None),
        ("parse", {"html": "<p>x</p>", "url": "https://a.com", "outputs": ["images"]}, "POST", "/parse", {"html": "<p>x</p>", "url": "https://a.com", "images": True}),
        ("search", {"query": "q"}, "POST", "/search", {"query": "q", "num_results": 5}),
        (
            "search",
            {"query": "q", "vertical": "news", "sort": "date", "from_date": "2026-01-01", "scrape": False, "highlights": True, "include_domains": ["a.com"]},
            "POST",
            "/search",
            {"query": "q", "num_results": 5, "vertical": "news", "sort": "date", "from_date": "2026-01-01", "scrape": False, "highlights": True, "include_domains": ["a.com"]},
        ),
        ("answer", {"question": "q", "schema": {"type": "object"}}, "POST", "/answer", {"question": "q", "depth": "standard", "schema": {"type": "object"}}),
        ("paper", {"id": "doi:10.1/a&b", "query": "x y", "limit": 3}, "GET", "/papers?id=doi%3A10.1%2Fa%26b&query=x+y&limit=3", None),
        ("paper", {"id": "pmid:1", "related": "citations"}, "GET", "/papers/related?id=pmid%3A1&mode=citations", None),
        ("brand", {"target": "a.com"}, "POST", "/brand", {"domain": "a.com"}),
        ("brand", {"target": "sam@a.com"}, "POST", "/brand", {"email": "sam@a.com"}),
        ("brand", {"target": "sam@a.com", "view": "styleguide"}, "POST", "/styleguide", {"domain": "a.com"}),
        ("brand", {"target": "https://a.com/x", "view": "styleguide"}, "POST", "/styleguide", {"url": "https://a.com/x"}),
        ("product", {"url": "https://a.com/shoe"}, "POST", "/product", {"url": "https://a.com/shoe"}),
        ("extract_site", {"url": "https://pypi.org/project/x/"}, "POST", "/extract/site", {"url": "https://pypi.org/project/x/", "limit": 20}),
        (
            "create_monitor",
            {"name": "n", "target": {"type": "page", "url": "https://a.com/", "include_selectors": ["#p"]}, "cron": "0 9 * * *", "timezone": "Asia/Kolkata"},
            "POST",
            "/monitors",
            {
                "name": "n",
                "target": {"type": "page", "url": "https://a.com/", "include_selectors": ["#p"]},
                "schedule": {"cron": "0 9 * * *", "timezone": "Asia/Kolkata"},
            },
        ),
        ("create_monitor", {"name": "n", "target": {"type": "search", "query": "q"}}, "POST", "/monitors", {"name": "n", "target": {"type": "search", "query": "q"}}),
        ("check_monitors", {}, "GET", "/monitors?page=1&limit=10", None),
        ("control_monitor", {"monitor_id": "abc", "action": "run"}, "POST", "/monitors/abc/run", None),
        ("control_monitor", {"monitor_id": "abc", "action": "pause"}, "PATCH", "/monitors/abc", {"status": "paused"}),
        ("control_monitor", {"monitor_id": "../x", "action": "delete"}, "DELETE", "/monitors/..%2Fx", None),
    ],
)
async def test_tools_send_requests_the_api_accepts(tool, arguments, method, path, body):
    failed, _ = await _call_tool(tool, arguments)
    call = _FakeClient.calls[-1]
    assert not failed
    assert (call["method"], call["url"], call["json"]) == (method, f"http://localhost:8000{path}", body)
    if path in _REQUESTS:
        _REQUESTS[path].model_validate(body)


async def test_invalid_arguments_never_reach_the_api():
    for tool, arguments in (
        ("create_monitor", {"name": "n", "target": {"type": "sitemap", "url": "https://a.com", "query": "q"}}),
        ("search", {"query": "q", "vertical": "shops"}),
        ("control_monitor", {"monitor_id": "abc", "action": "explode"}),
        ("browser_act", {"session_id": "abc", "actions": [{"type": "click"}]}),
        ("batch_scrape", {"urls": []}),
        ("job_status", {"job_id": "abc", "kind": "crawl"}),
    ):
        assert (await _call_tool(tool, arguments))[0]
    assert _FakeClient.calls == []


async def test_check_monitors_joins_the_monitor_and_its_changes(monkeypatch):
    answers = {"/monitors/abc": {"monitor_id": "abc"}, "/monitors/abc/changes?page=1&limit=10": {"changes": [{"summary": "s"}], "total": 1}}

    async def call_api(method, path):
        return answers.get(path, {"error": "Monitor not found: x", "code": "resource_not_found"})

    monkeypatch.setattr(client, "call_api", call_api)
    assert await client.check_monitors("abc") == {"monitor": {"monitor_id": "abc"}, "changes": [{"summary": "s"}], "total": 1}
    assert (await client.check_monitors("x"))["code"] == "resource_not_found"


async def test_long_answers_are_cut_to_the_limit():
    link = {"url": "https://example.com/" + "x" * 60, "text": "y" * 40}
    _FakeClient.response = _FakeResponse(200, {"success": True, "markdown": "m" * 400_000, "links": [link] * 5_000})
    failed, text = await _call_tool("scrape", {"url": "https://a.com"})
    body = json.loads(text)
    assert not failed
    assert 40_000 < len(text) <= 50_000
    assert body["success"] is body["truncated"] is True
    assert body["markdown"].endswith("of 400000 characters shown]") and len(body["markdown"]) > 10_000
    assert body["links"][0] == link and body["links"][-1].endswith("of 5000 items shown]") and len(body["links"]) > 50

    assert len((await _call_tool("scrape", {"url": "https://a.com", "max_chars": 2_000}))[1]) <= 2_000
    assert (await _call_tool("scrape", {"url": "https://a.com", "max_chars": 10}))[0]


def test_answers_that_fit_are_left_alone_and_unshrinkable_ones_refused():
    body = {"a": ["x" * 100] * 3}
    assert bounded(body, 1_000) == body
    assert bounded({str(n): n for n in range(10_000)}, 1_000)["code"] == "response_too_large"


async def test_crawl_status_pages_and_escapes_the_job_id():
    await client.crawl_status("abc", page=3, limit=20)
    assert _FakeClient.calls[-1]["url"] == "http://localhost:8000/crawl/abc?page=3&limit=20"
    await client.crawl_status("../usage")
    assert _FakeClient.calls[-1]["url"] == "http://localhost:8000/crawl/..%2Fusage?page=1&limit=10"


async def test_unset_page_fields_leave_room_for_the_text():
    page = ScrapeResponse(success=True, url="https://a.com", markdown="m" * 5_000, metadata={"url": "https://a.com", "status_code": 200}).model_dump(mode="json")
    _FakeClient.response = _FakeResponse(200, page)
    scraped = json.loads((await _call_tool("scrape", {"url": "https://a.com", "max_chars": 1_000}))[1])
    assert scraped["markdown"].startswith("mmm") and "links" not in scraped and "author" not in scraped["metadata"]
    _FakeClient.response = _FakeResponse(200, {"job_id": "abc", "results": [page] * 5})
    results = json.loads((await _call_tool("crawl_status", {"job_id": "abc", "max_chars": 3_000}))[1])["results"]
    assert results[0]["url"] == "https://a.com"
    _FakeClient.response = _FakeResponse(200, {"success": True, "data": {"price": None}})
    assert json.loads((await _call_tool("agent", {"prompt": "goal"}))[1])["data"] == {"price": None}


async def test_parse_file_uploads_documents_only(tmp_path):
    report, notes = tmp_path / "Report.PDF", tmp_path / ".env"
    report.write_bytes(b"%PDF-1.7")
    notes.write_text("SECRET=1")
    _FakeClient.response = _FakeResponse(200, {"success": True, "markdown": "m" * 5_000})
    failed, text = await _call_tool("parse_file", {"path": str(report), "pages": "1-2", "max_chars": 2_000})
    assert not failed and json.loads(text)["truncated"] and len(text) <= 2_000
    call = _FakeClient.calls[-1]
    assert (call["url"], call["file"], call["data"]) == ("http://localhost:8000/parse/file", ("Report.PDF", b"%PDF-1.7"), {"pages": "1-2", "ocr": "auto"})
    for path, code in ((notes, "unsupported_document"), (tmp_path / "a.txt", "unsupported_document"), (tmp_path / "none.pdf", "file_unreadable")):
        assert json.loads((await _call_tool("parse_file", {"path": str(path)}))[1])["code"] == code
    assert len(_FakeClient.calls) == 1


async def test_screenshot_returns_a_picture():
    _FakeClient.response = _FakeResponse(200, {"success": True, "screenshot_base64": base64.b64encode(b"JPEG").decode(), "warnings": ["slow"]})
    _, content = await _call("screenshot", {"url": "https://a.com", "dark": True})
    assert (content[0].type, base64.b64decode(content[0].data), content[1].text) == ("image", b"JPEG", "slow")
    body = _FakeClient.calls[-1]["json"]
    ScrapeRequest.model_validate(body)
    assert (body["screenshot_fullpage"], body["color_scheme"], body["screenshot_options"]) == (False, "dark", {"format": "jpeg", "quality": 75})
    for arguments in ({"full_page": True}, {"selector": "#chart", "mobile": True}):
        await _call("screenshot", {"url": "https://a.com", **arguments})
        ScrapeRequest.model_validate(_FakeClient.calls[-1]["json"])

    _FakeClient.response = _FakeResponse(200, content=b"PNG")
    _, content = await _call("screenshot", {"session_id": "abc"})
    assert base64.b64decode(content[0].data) == b"PNG" and _FakeClient.calls[-1]["url"].endswith("/browser/sessions/abc/screenshot")


async def test_screenshot_explains_why_there_is_no_picture():
    async def _error(arguments):
        return json.loads((await _call_tool("screenshot", arguments))[1])

    _FakeClient.response = _FakeResponse(503, {"error": "Browser pool unavailable", "code": "browser_unavailable"})
    assert await _error({"url": "https://a.com"}) == {"error": "Browser pool unavailable", "code": "browser_unavailable"}
    assert (await _error({"session_id": "abc"}))["code"] == "browser_unavailable"
    _FakeClient.response = _FakeResponse(200, {"success": True, "warnings": ["Screenshot not taken: no visible element matches '#x'"]})
    assert "no visible element" in (await _error({"url": "https://a.com", "selector": "#x"}))["error"]
    _FakeClient.response = _FakeResponse(200, content=b"x" * 4_000_000)
    assert (await _error({"session_id": "abc"}))["code"] == "response_too_large"
    assert (await _error({}))["code"] == (await _error({"url": "https://a.com", "session_id": "abc"}))["code"] == "validation_error"
