import sys
from pathlib import Path

import httpx
import pytest
from starlette.routing import Match

from pawgrab.main import app

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from pawgrab_sdk import AgentOptions, PawgrabClient, PawgrabError  # noqa: E402

CALLS = {
    "scrape": ("https://example.com",),
    "scrape_sync": ("https://example.com",),
    "agent": ("goal", AgentOptions(urls=["https://example.com"], effort="low")),
    "agent_sync": ("goal",),
    "search": ("q",),
    "search_sync": ("q",),
    "crawl": ("https://example.com",),
    "crawl_sync": ("https://example.com",),
    "get_crawl_status": ("abcdefabcdef",),
    "cancel_crawl": ("abcdefabcdef",),
    "batch_scrape": (["https://example.com"],),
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
}


def _client(handler):
    client = PawgrabClient("http://test", api_key="k")
    transport = httpx.MockTransport(handler)
    client._client = httpx.AsyncClient(base_url="http://test", headers=client._headers(), transport=transport)
    client._sync_client = httpx.Client(base_url="http://test", headers=client._headers(), transport=transport)
    return client


def test_every_method_is_covered():
    public = {n for n in vars(PawgrabClient) if not n.startswith("_")} - {"close", "wait_for_crawl"}
    assert public == set(CALLS)


@pytest.mark.parametrize("name", CALLS)
async def test_method_targets_an_existing_route(name):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"session_id": "s"})

    result = getattr(_client(handler), name)(*CALLS[name])
    if not name.endswith("_sync"):
        await result
    scope = {"type": "http", "method": seen[0].method, "path": seen[0].url.path, "headers": []}
    assert any(route.matches(scope)[0] is Match.FULL for route in app.routes)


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
