from unittest.mock import AsyncMock

import pytest

from pawgrab.config import settings
from pawgrab.engine import activity
from pawgrab.engine.fetcher import FetchResult
from tests.conftest import ADMIN, app_client

_PAGE = (
    "<html><head><title>A\n Title</title></head><body><nav>menu</nav><article><h1>Head</h1><p>"
    + "ordinary words to read here " * 60
    + "</p><script>alert(1)</script></article></body></html>"
)


@pytest.fixture
def fetched(monkeypatch):
    fetch = AsyncMock(side_effect=lambda url, **_: FetchResult(_PAGE, 200, url))
    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    return fetch


@pytest.fixture
def found(monkeypatch):
    results = [
        {"position": 1, "title": "Why [x]\nmatters", "link": "https://a.com/1", "snippet": "One\n two"},
        {"position": 2, "title": "", "link": "https://b.com/(2)", "snippet": ""},
    ]
    serp = {"results": results, "answers": [], "infoboxes": [], "suggestions": [], "corrections": [], "unresponsive_engines": [], "timings": [], "page": 1}
    run = AsyncMock(side_effect=lambda *a, **k: {**serp, "results": list(results)})
    monkeypatch.setattr("pawgrab.api.search.run_search", run)
    return run


@pytest.mark.parametrize(
    ("path", "url"),
    [
        ("/r/https://a.com/x", "https://a.com/x"),
        ("/r/a.com/x", "https://a.com/x"),
        ("/r/https:/a.com/x", "https://a.com/x"),
        ("/r/https://a.com/x?id=3&format=json&_format=text", "https://a.com/x?id=3&format=json"),
        ("/r/https%3A%2F%2Fa.com%2Fx%3Fid%3D3%26q%3Da%2526b?_js=false", "https://a.com/x?id=3&q=a%26b"),
        ("/r/https://a.com/a%2Fb%20c", "https://a.com/a%2Fb%20c"),
        ("/r/https://a.com/r/1", "https://a.com/r/1"),
    ],
)
async def test_the_page_address_survives_the_trip(client, fetched, path, url):
    resp = await client.get(path)
    assert resp.status_code == 200, resp.text
    assert fetched.await_args_list[0].args[0] == url


async def test_read_returns_markdown_text_or_json(client, fetched):
    resp = await client.get("/r/https://a.com/")
    assert resp.headers["content-type"] == "text/plain; charset=utf-8" and resp.headers["x-content-type-options"] == "nosniff"
    assert resp.text.startswith("Title: A Title\nURL: https://a.com/\n\n") and "ordinary words" in resp.text
    assert (await client.get("/r/https://a.com/", headers={"Accept": "text/markdown"})).headers["content-type"].startswith("text/markdown")
    as_json = await client.get("/r/https://a.com/", headers={"Accept": "application/json"})
    assert as_json.json()["success"] is True and "ordinary words" in as_json.json()["markdown"]
    html = await client.get("/r/https://a.com/?_format=html&_selector=h1")
    assert html.headers["content-type"].startswith("text/plain") and "<h1" in html.text and "ordinary" not in html.text


@pytest.mark.parametrize(
    "path", ["/r/", "/r/https://a.com/?_format=pdf", "/r/https://a.com/?_timeout=5", "/r/https://a.com/?_selector=div[[", "/r/ftp://a.com/", "/s/", "/s/x?num=50"]
)
async def test_bad_requests_are_422(client, fetched, found, path):
    resp = await client.get(path)
    assert (resp.status_code, resp.json()["code"]) == (422, "validation_error"), resp.text
    fetched.assert_not_awaited()


async def test_validation_errors_name_the_option(client):
    assert "_timeout" in (await client.get("/r/https://a.com/?_timeout=5")).json()["details"]


async def test_failures_keep_the_error_envelope(client, fetched):
    fetched.side_effect = lambda url, **_: FetchResult("", 503, url)
    resp = await client.get("/r/https://a.com/")
    assert (resp.status_code, resp.json()["code"]) == (502, "fetch_failed") and "503" in resp.json()["error"]
    fetched.side_effect = lambda url, **_: FetchResult("<html><body><p>This page is gone</p></body></html>", 404, url)
    assert (await client.get("/r/https://a.com/")).text == "URL: https://a.com/\nStatus: 404\n\nThis page is gone\n"
    private = await client.get("/r/http://169.254.169.254/latest")
    assert private.status_code == 400


async def test_search_returns_a_markdown_list(client, found, fetched):
    resp = await client.get("/s/c%2B%2B+move%20semantics?num=2&site=a.com&site=b.com&time_range=week")
    assert (
        found.await_args.args == ("c++ move semantics (site:a.com OR site:b.com)",)
        and found.await_args.kwargs["num_results"] == 6
        and found.await_args.kwargs["time_range"] == "week"
    )
    assert resp.text == "# Search results for c++ move semantics\n\n1. [Why \\[x\\] matters](<https://a.com/1>)\n   One two\n2. [https://b.com/(2)](<https://b.com/(2)>)\n"
    fetched.assert_not_awaited()
    assert "b.com" not in (await client.get("/s/x?site=a.com")).text
    assert "## A Title\n\nURL: https://a.com/1" in (await client.get("/s/x?read=true&site=a.com")).text
    as_json = (await client.get("/s/x", headers={"Accept": "application/json"})).json()
    assert [r["link"] for r in as_json["search_results"]] == ["https://a.com/1", "https://b.com/(2)"]
    found.side_effect = lambda *a, **k: {**dict.fromkeys(("answers", "infoboxes", "suggestions", "corrections", "unresponsive_engines", "timings"), []), "results": [], "page": 1}
    assert "No results." in (await client.get("/s/x")).text


async def test_shortcuts_follow_the_same_access_rules(monkeypatch, fake_redis, fetched, found, capsys):
    monkeypatch.setattr(settings, "api_key", "admin-secret")
    activity._local.clear()
    async with app_client() as c:
        assert (await c.get("/r/https://a.com/")).status_code == 401
        assert (await c.get("/s/x")).status_code == 401
        key = (await c.post("/keys", json={"name": "k", "scopes": ["scrape"], "allowed_domains": ["a.com"]}, headers=ADMIN)).json()["key"]
        auth = {"Authorization": f"Bearer {key}"}
        assert (await c.get("/r/https://a.com/", headers=auth)).status_code == 200
        assert (await c.get("/r/https://b.com/", headers=auth)).json()["code"] == "domain_not_allowed"
        assert (await c.get("/s/x", headers=auth)).status_code == 403
        await c.get("/r/https://user:hunter2@a.com/", headers=ADMIN)
        log = (await c.get("/activity", params={"endpoint": "/r/{url:path}"}, headers=ADMIN)).json()
    assert log["total"] == 3 and "hunter2" not in str(fake_redis.data["pawgrab:activity"])
    assert "/r/https://user" not in capsys.readouterr().out
