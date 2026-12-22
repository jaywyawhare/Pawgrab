from unittest.mock import AsyncMock, patch

import pytest

from pawgrab import __version__
from pawgrab.config import settings


@pytest.fixture
def redis_expected(monkeypatch):
    """Set whether the operator configured Redis."""

    def set_expected(expected):
        fields = settings.model_fields_set - {"redis_url"} | ({"redis_url"} if expected else set())
        monkeypatch.setattr(settings, "__pydantic_fields_set__", fields)

    return set_expected


async def test_health_reports_every_check(client):
    resp = await client.get("/health")
    data = resp.json()
    assert data["checks"]["api"] == "ok"
    assert data["version"] == __version__
    assert data["status"] in ("ok", "degraded", "unhealthy")
    assert "memory" in data["checks"]


async def test_health_configured_redis_unavailable(client, redis_expected):
    redis_expected(True)
    with patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, side_effect=Exception("no redis")):
        resp = await client.get("/health")

    data = resp.json()
    assert resp.status_code == 503
    assert data["checks"]["redis"] == "unavailable"
    assert data["status"] == "unhealthy"


async def test_health_without_redis_is_degraded(client, redis_expected):
    """Plain scrapes work without Redis, so a server never given one must not be taken out of service."""
    redis_expected(False)
    with patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, side_effect=Exception("no redis")):
        resp = await client.get("/health")
    assert (resp.status_code, resp.json()["status"]) == (200, "degraded")


async def test_health_redis_ok_browser_unavailable(client):
    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(return_value=True)
    with (
        patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, return_value=mock_redis),
        patch("pawgrab.dependencies.get_browser_pool", new_callable=AsyncMock, side_effect=Exception("no browser")),
    ):
        resp = await client.get("/health")

    data = resp.json()
    assert resp.status_code == 200
    assert data["checks"]["redis"] == "ok"
    assert data["checks"]["browser_pool"] == "unavailable"
    assert data["status"] == "degraded"


async def test_status_endpoint(client):
    resp = await client.get("/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["service"] == "pawgrab"
    assert data["version"] == __version__
    assert data["status"] == "ok"
