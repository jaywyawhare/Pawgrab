from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pawgrab.config import settings
from pawgrab.middleware.rate_limit import APIRateLimitMiddleware


def _make_app(rpm: int = 600) -> FastAPI:
    app = FastAPI()
    app.add_middleware(APIRateLimitMiddleware, rpm=rpm)

    @app.get("/test")
    def handler():
        return {"ok": True}

    return app


class TestClientKeyExtraction:
    def _key(self, monkeypatch, headers, host="1.2.3.4", **config):
        for name, value in config.items():
            monkeypatch.setattr(settings, name, value)
        req = MagicMock()
        req.headers = headers
        req.client = MagicMock(host=host) if host else None
        return APIRateLimitMiddleware(_make_app(), rpm=600)._get_client_key(req)

    def test_valid_token_used_as_key(self, monkeypatch):
        assert self._key(monkeypatch, {"Authorization": "Bearer mytoken123"}, api_key="mytoken123") == "key:mytoken123"
        assert self._key(monkeypatch, {"Authorization": "Bearer vip"}, api_key="", api_rate_limits='{"vip": 5}') == "key:vip"

    def test_made_up_token_does_not_get_its_own_bucket(self, monkeypatch):
        assert self._key(monkeypatch, {"Authorization": "Bearer random1"}, api_key="") == "ip:1.2.3.4"
        assert self._key(monkeypatch, {"Authorization": "Bearer random1"}, api_key="real") == "ip:1.2.3.4"

    def test_forwarded_for_prefix_cannot_be_spoofed(self, monkeypatch):
        """Proxies append, so everything left of the last untrusted hop is client-supplied."""
        headers = {"X-Forwarded-For": "6.6.6.6, 9.9.9.9, 192.168.1.2"}
        assert self._key(monkeypatch, headers, host="192.168.1.1", trusted_proxy_ips="192.168.1.1,192.168.1.2") == "ip:9.9.9.9"
        assert self._key(monkeypatch, headers, host="192.168.1.1", trusted_proxy_ips="192.168.0.0/16") == "ip:9.9.9.9"

    @pytest.mark.parametrize(
        "headers,host,trusted,expected",
        [
            ({}, "1.2.3.4", "", "ip:1.2.3.4"),
            ({}, None, "", "ip:unknown"),
            ({"X-Forwarded-For": "10.0.0.1"}, "192.168.1.1", "192.168.1.1", "ip:10.0.0.1"),
            ({"X-Forwarded-For": "10.0.0.1"}, "1.2.3.4", "192.168.1.1", "ip:1.2.3.4"),
        ],
        ids=["ip_without_auth", "no_client_address", "trusted_proxy", "untrusted_proxy"],
    )
    def test_address_used_without_a_key(self, monkeypatch, headers, host, trusted, expected):
        assert self._key(monkeypatch, headers, host=host, trusted_proxy_ips=trusted) == expected


class TestSkipPaths:
    @pytest.mark.parametrize("path", ["/health", "/docs"])
    def test_not_rate_limited(self, path):
        client = TestClient(_make_app(rpm=1))
        assert client.get(path).status_code != 429
        assert client.get(path).status_code != 429


class TestRateLimitHeaders:
    def test_response_includes_headers(self):
        resp = TestClient(_make_app(rpm=100)).get("/test")
        assert resp.status_code == 200
        assert resp.headers.get("x-ratelimit-limit") == "100"
        assert "x-ratelimit-remaining" in resp.headers


async def test_rate_limit_exceeded_returns_429():
    from starlette.requests import Request

    app = _make_app(rpm=1)
    middleware = APIRateLimitMiddleware(app, rpm=1)

    mock_limiter = MagicMock()
    mock_limiter.has_capacity.return_value = False
    mock_limiter.max_rate = 1

    async def _mock_get_limiter(key):
        return mock_limiter

    middleware._get_limiter = _mock_get_limiter

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/scrape",
        "query_string": b"",
        "headers": [],
        "app": app,
    }
    request = Request(scope)
    request.state.request_id = "test-id"

    response = await middleware.dispatch(request, AsyncMock())
    assert response.status_code == 429
    assert response.headers.get("Retry-After") == "60"


async def test_per_key_limit_is_reported_and_bad_config_is_ignored(monkeypatch):
    monkeypatch.setattr(settings, "api_rate_limits", '{"vip": 5, "zero": 0, "text": "x"}')
    resp = TestClient(_make_app(rpm=100)).get("/test", headers={"Authorization": "Bearer vip"})
    assert resp.headers["x-ratelimit-limit"] == "5"
    resp = TestClient(_make_app(rpm=100)).get("/test", headers={"Authorization": "Bearer zero"})
    assert resp.headers["x-ratelimit-limit"] == "100"
    monkeypatch.setattr(settings, "api_rate_limits", "[1]")
    assert TestClient(_make_app(rpm=100)).get("/test").status_code == 200
