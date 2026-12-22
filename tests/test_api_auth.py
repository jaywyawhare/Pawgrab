from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from pawgrab.config import settings
from pawgrab.engine import analytics
from pawgrab.main import create_app


async def test_health_exempt_from_auth(client):
    resp = await client.get("/health")
    assert resp.status_code in (200, 503)


async def test_status_exempt_from_auth(client):
    resp = await client.get("/status")
    assert resp.status_code == 200


async def test_scrape_without_auth_key_passes(client):
    resp = await client.post("/scrape", json={"url": "not-valid"})

    assert resp.status_code == 422


async def test_metrics_requires_auth_when_key_set():
    """/metrics is not auth-exempt; it needs the key."""

    with patch.object(settings, "api_key", "test-secret-key"):
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r_noauth = await c.get("/metrics")
            r_auth = await c.get("/metrics", headers={"Authorization": "Bearer test-secret-key"})
    assert r_noauth.status_code == 401
    assert r_auth.status_code != 401


async def test_bad_request_id_header_is_replaced():
    """A malformed client X-Request-ID must not be reflected verbatim."""

    from pawgrab.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/health", headers={"X-Request-ID": "bad id\r\ninjected: 1"})
    returned = resp.headers.get("x-request-id", "")
    assert returned != "bad id\r\ninjected: 1"
    assert "\n" not in returned and " " not in returned


@pytest.fixture
async def guarded(monkeypatch):
    """A client for an app that requires the key ``test-secret-key``."""

    monkeypatch.setattr(settings, "api_key", "test-secret-key")
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


async def test_non_ascii_key_is_rejected_not_a_crash(guarded):
    resp = await guarded.get("/metrics", headers={"Authorization": b"Bearer caf\xe9"})
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "path",
    ["/health/../metrics", "//metrics", "/health/", "/docs/../usage", "/dead-letters", "/usage", "/health/capabilities", "/v2/scrape", "/crawl/abcdefabcdef/stream", "/dashboard/"],
)
async def test_only_the_exact_public_paths_skip_auth(guarded, path):
    assert (await guarded.get(path)).status_code == 401


async def test_dashboard_page_is_public_but_its_data_is_not(guarded):
    """Browsers cannot send the key when opening a page, so the page is static and asks for it."""
    page = await guarded.get("/dashboard")
    assert (page.status_code, page.headers["content-type"].split(";")[0]) == (200, "text/html")
    assert (await guarded.get("/health/capabilities")).status_code == 401


async def test_host_header_cannot_spoof_a_public_path(guarded):
    resp = await guarded.get("/usage", headers={"Host": "test/health?"})
    assert resp.status_code == 401


async def test_wrong_keys_are_rate_limited_by_address(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "test-secret-key")
    monkeypatch.setattr(settings, "api_rate_limit_rpm", 3)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        codes = [(await c.get("/usage", headers={"Authorization": f"Bearer guess{i}"})).status_code for i in range(5)]
        assert codes == [401, 401, 401, 429, 429]
        assert (await c.get("/usage", headers={"Authorization": "bearer test-secret-key"})).status_code == 200


async def test_usage_tracking_is_bounded_by_routes_and_valid_clients(guarded, monkeypatch):
    """Raw paths and rejected keys would let anyone grow the in-memory tracker without limit."""

    tracker = analytics.UsageTracker()
    monkeypatch.setattr(analytics, "usage_tracker", tracker)
    ok = {"Authorization": "Bearer test-secret-key"}
    for i in range(3):
        await guarded.get(f"/usage/client{i}", headers=ok)
        await guarded.get(f"/nope/{i}", headers=ok)
        await guarded.get("/usage", headers={"Authorization": f"Bearer guess{i}"})
    summary = tracker.get_summary()
    assert summary["unique_clients"] == 2
    assert set(summary["endpoints"]) == {"/usage/{client_key}", "unmatched"}


@pytest.mark.parametrize("path", ["/parse", "/crawl", "/v2/scrape"])
@pytest.mark.parametrize("declared", [True, False])
async def test_oversized_bodies_are_refused(client, monkeypatch, path, declared):
    monkeypatch.setattr(settings, "max_request_body_bytes", 1000)

    async def chunks():
        for _ in range(5):
            yield b"x" * 500

    resp = await client.post(path, content=b"x" * 2500 if declared else chunks(), headers={"Content-Type": "application/json", "Idempotency-Key": "k"})
    assert (resp.status_code, resp.json()["success"]) == (413, False)


async def test_method_not_allowed_keeps_its_headers(client):
    resp = await client.get("/scrape")
    assert (resp.status_code, resp.json()["code"]) == (405, "validation_error")
    assert "POST" in resp.headers["allow"]


@pytest.mark.parametrize("path", ["/dead-letters", "/schedules", "/schedule/abcdefabcdef", "/crawl"])
async def test_redis_outage_is_a_503(client, path):
    resp = await client.get(path)
    assert (resp.status_code, resp.json()["code"]) == (503, "queue_unavailable")


async def test_unexpected_errors_keep_the_envelope_and_request_id(client, monkeypatch):
    async def boom():
        raise ValueError("secret detail")

    monkeypatch.setattr("pawgrab.api.index.index_engine.stats", boom)
    resp = await client.get("/index/stats", headers={"X-Request-ID": "abc123"})
    assert (resp.status_code, resp.json()["code"]) == (500, "internal_error")
    assert resp.headers["x-request-id"] == resp.json()["request_id"] == "abc123"
    assert "secret detail" not in resp.text
