from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import pawgrab.dependencies as deps
from pawgrab.config import settings
from pawgrab.engine import fetcher
from pawgrab.engine.fetcher import FetchResult, _pick_proxy, fetch_page
from pawgrab.engine.proxy_pool import ProxyEntry, ProxyPool, RotationPolicy
from pawgrab.main import app


def _settings(**overrides):
    defaults = dict(
        proxy_urls="",
        proxy_url="",
        proxy_rotation_policy="round_robin",
        proxy_health_check=False,
        proxy_offer_limit=25,
        proxy_evict_after_failures=3,
        proxy_backoff_seconds=60,
    )
    return patch("pawgrab.engine.proxy_pool.settings", **(defaults | overrides))


class TestProxyEntry:
    def test_initial_state(self):
        e = ProxyEntry(url="http://p1:8080")
        assert e.ok is True
        assert e.speed == 0.0
        assert e.offered == 0
        assert e.succeed == 0
        assert e.failures == 0

    def test_mark_success(self):
        e = ProxyEntry(url="http://p1:8080")
        e.mark_success(speed=0.5)
        assert e.ok is True
        assert e.succeed == 1
        assert e.recent_succeed == 1
        assert e.speed == 0.5
        assert e.reanimate_after is None

    def test_mark_success_ema_speed(self):
        e = ProxyEntry(url="http://p1:8080")
        e.mark_success(speed=1.0)
        e.mark_success(speed=0.0)

        assert round(e.speed, 2) == 0.7

    def test_mark_failure(self):
        e = ProxyEntry(url="http://p1:8080")
        e.mark_failure(is_timeout=False, backoff_seconds=30)
        assert e.ok is False
        assert e.failures == 1
        assert e.recent_failures == 1
        assert e.timeouts == 0
        assert e.reanimate_after is not None

    def test_mark_failure_timeout(self):
        e = ProxyEntry(url="http://p1:8080")
        e.mark_failure(is_timeout=True, backoff_seconds=30)
        assert e.timeouts == 1
        assert e.recent_timeouts == 1

    def test_should_skip_when_ok(self):
        e = ProxyEntry(url="http://p1:8080")
        assert e.should_skip(offer_limit=25) is False

    def test_should_skip_when_not_ok(self):
        e = ProxyEntry(url="http://p1:8080")
        e.ok = False
        e.reanimate_after = time.monotonic() + 9999
        assert e.should_skip(offer_limit=25) is True

    def test_should_skip_offer_limit(self):
        e = ProxyEntry(url="http://p1:8080")
        e.recent_offered = 25
        assert e.should_skip(offer_limit=25) is True

    def test_should_skip_reanimates_after_backoff(self):
        e = ProxyEntry(url="http://p1:8080")
        e.ok = False
        e.reanimate_after = time.monotonic() - 1
        assert e.should_skip(offer_limit=25) is False
        assert e.ok is True
        assert e.reanimated == 1

    def test_should_evict(self):
        e = ProxyEntry(url="http://p1:8080")
        e.recent_succeed = 0
        e.recent_failures = 3
        assert e.should_evict(failure_threshold=3) is True

    def test_should_not_evict_with_successes(self):
        e = ProxyEntry(url="http://p1:8080")
        e.recent_succeed = 1
        e.recent_failures = 5
        assert e.should_evict(failure_threshold=3) is False

    def test_should_not_evict_below_threshold(self):
        e = ProxyEntry(url="http://p1:8080")
        e.recent_succeed = 0
        e.recent_failures = 2
        assert e.should_evict(failure_threshold=3) is False

    def test_snapshot(self):
        e = ProxyEntry(url="http://p1:8080")
        e.mark_success(speed=0.5)
        s = e.snapshot()
        assert s["url"] == "http://p1:8080"
        assert s["ok"] is True
        assert s["succeed"] == 1
        assert s["speed"] == 0.5


class TestProxyPool:
    async def test_add_remove(self):
        pool = ProxyPool()
        assert pool.add_proxy("http://p1:8080") is True
        assert pool.add_proxy("http://p1:8080") is False
        assert pool.remove_proxy("http://p1:8080") is True
        assert pool.remove_proxy("http://p1:8080") is False
        await pool.stop()

    async def test_get_proxy_empty(self):
        pool = ProxyPool()
        result = await pool.get_proxy()
        assert result is None

    async def test_tiered_proxy_escalation(self):
        pool = ProxyPool()
        pool.add_proxy("http://dc:8080")
        pool.add_proxy("http://res:8080", tier="premium")

        std = await pool.get_proxy()
        assert std.url == "http://dc:8080" and std.tier == "standard"

        prem = await pool.get_proxy(premium=True)
        assert prem.url == "http://res:8080" and prem.tier == "premium"

    async def test_no_premium_returns_none(self):
        pool = ProxyPool()
        pool.add_proxy("http://dc:8080")
        assert await pool.get_proxy(premium=True) is None

    async def test_round_robin(self):
        pool = ProxyPool()
        pool._policy = RotationPolicy.ROUND_ROBIN
        pool.add_proxy("http://p1:8080")
        pool.add_proxy("http://p2:8080")
        e1 = await pool.get_proxy()
        e2 = await pool.get_proxy()
        assert e1.url == "http://p1:8080"
        assert e2.url == "http://p2:8080"
        e3 = await pool.get_proxy()
        assert e3.url == "http://p1:8080"
        await pool.stop()

    async def test_random_policy(self):
        pool = ProxyPool()
        pool._policy = RotationPolicy.RANDOM
        pool.add_proxy("http://p1:8080")
        pool.add_proxy("http://p2:8080")
        results = set()
        for _ in range(20):
            e = await pool.get_proxy()
            results.add(e.url)
        assert len(results) >= 1
        await pool.stop()

    async def test_least_used(self):
        pool = ProxyPool()
        pool._policy = RotationPolicy.LEAST_USED
        pool.add_proxy("http://p1:8080")
        pool.add_proxy("http://p2:8080")

        e1 = await pool.get_proxy()

        e2 = await pool.get_proxy()
        assert {e1.url, e2.url} == {"http://p1:8080", "http://p2:8080"}
        await pool.stop()

    async def test_skip_unhealthy(self):
        pool = ProxyPool()
        pool._policy = RotationPolicy.ROUND_ROBIN
        pool.add_proxy("http://p1:8080")
        pool.add_proxy("http://p2:8080")

        pool._entries[0].ok = False
        pool._entries[0].reanimate_after = time.monotonic() + 9999
        e = await pool.get_proxy()
        assert e.url == "http://p2:8080"
        await pool.stop()

    async def test_all_unhealthy_returns_none(self):
        pool = ProxyPool()
        pool.add_proxy("http://p1:8080")
        pool._entries[0].ok = False
        pool._entries[0].reanimate_after = time.monotonic() + 9999
        result = await pool.get_proxy()
        assert result is None
        await pool.stop()

    async def test_pool_stats(self):
        pool = ProxyPool()
        pool.add_proxy("http://p1:8080")
        pool.add_proxy("http://p2:8080")
        pool._entries[1].ok = False
        stats = pool.pool_stats()
        assert stats["total"] == 2
        assert stats["active"] == 1
        assert stats["evicted"] == 1
        assert stats["policy"] == "round_robin"
        await pool.stop()

    async def test_snapshot(self):
        pool = ProxyPool()
        pool.add_proxy("http://p1:8080")
        snap = pool.snapshot()
        assert len(snap) == 1
        assert snap[0]["url"] == "http://p1:8080"
        await pool.stop()

    async def test_start_loads_from_settings(self):
        with _settings(proxy_urls="http://a:1,http://b:2", proxy_rotation_policy="random"):
            pool = ProxyPool()
            await pool.start()
            assert len(pool._entries) == 2
            assert pool._policy == RotationPolicy.RANDOM
            await pool.stop()


async def test_proxy_api_add_list_remove_stats():
    deps._proxy_pool = None

    with _settings():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post("/proxy/pool", json={"url": "http://proxy1:8080"})
            assert r.status_code == 200
            assert r.json()["success"] is True

            r = await client.post("/proxy/pool", json={"url": "http://proxy1:8080"})
            assert r.json()["success"] is False

            r = await client.get("/proxy/pool")
            assert r.status_code == 200
            proxies = r.json()["proxies"]
            assert len(proxies) == 1
            assert proxies[0]["url"] == "http://proxy1:8080"

            r = await client.get("/proxy/pool/stats")
            assert r.status_code == 200
            stats = r.json()
            assert stats["total"] == 1
            assert stats["active"] == 1

            r = await client.delete("/proxy/pool/http://proxy1:8080")
            assert r.status_code == 200

            r = await client.delete("/proxy/pool/http://nope:1234")
            assert r.status_code == 404

    await deps.shutdown_proxy_pool()


async def test_fetch_page_uses_proxy_pool():
    mock_entry = ProxyEntry(url="http://pool-proxy:8080")
    mock_pool = AsyncMock()
    mock_pool.get_proxy = AsyncMock(return_value=mock_entry)
    mock_result = FetchResult(html="<html>OK</html>", status_code=200, url="https://example.com")
    with patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, return_value=mock_result) as mock_curl:
        _result = await fetch_page("https://example.com", proxy_pool=mock_pool)

        call_kwargs = mock_curl.call_args
        assert call_kwargs.kwargs.get("proxy") == "http://pool-proxy:8080"

        assert mock_entry.succeed == 1
        assert mock_entry.ok is True


async def test_fetch_page_marks_failure_on_exception():
    mock_entry = ProxyEntry(url="http://pool-proxy:8080")
    mock_pool = AsyncMock()
    mock_pool.get_proxy = AsyncMock(return_value=mock_entry)
    with patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, side_effect=Exception("timeout")):
        with pytest.raises(Exception, match="timeout"):
            await fetch_page("https://example.com", proxy_pool=mock_pool)

        assert mock_entry.ok is False
        assert mock_entry.failures == 1


async def test_fetch_page_works_without_proxy_pool():
    mock_result = FetchResult(html="<html>OK</html>", status_code=200, url="https://example.com")
    with patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, return_value=mock_result) as mock_curl:
        _result = await fetch_page("https://example.com")
        call_kwargs = mock_curl.call_args
        assert call_kwargs.kwargs.get("proxy") is None


async def test_offer_limit_does_not_leave_the_pool_empty(monkeypatch):
    """A lone proxy past its limit used to yield None, and the fetch went out directly."""
    monkeypatch.setattr(settings, "proxy_offer_limit", 2)
    pool = ProxyPool()
    pool._entries = [ProxyEntry(url="http://p:1")]
    assert all([await pool.get_proxy() for _ in range(5)])


async def test_unhealthy_proxy_is_reused_instead_of_connecting_directly():
    pool = ProxyPool()
    pool._entries = [ProxyEntry(url="http://p:1"), ProxyEntry(url="http://p:2")]
    pool._entries[1].mark_failure(backoff_seconds=10)
    pool._entries[0].mark_failure(backoff_seconds=60)
    assert (await _pick_proxy(pool)).url == "http://p:2"
    assert (await _pick_proxy(pool, premium=True)).url == "http://p:2"


@pytest.mark.parametrize("via_browser,exc,ok", [(False, "ssl", True), (False, "timeout", False), (True, "page", True), (True, "proxy", False)])
async def test_only_proxy_faults_take_a_proxy_out(via_browser, exc, ok):
    from curl_cffi.requests.exceptions import SSLError

    error = {"ssl": SSLError("bad cert"), "timeout": TimeoutError("t"), "page": RuntimeError("net::ERR_ABORTED"), "proxy": RuntimeError("net::ERR_PROXY_CONNECTION_FAILED")}[exc]
    pool = ProxyPool()
    pool._entries = [ProxyEntry(url="http://p:1")]
    target = "_fetch_with_browser" if via_browser else "_fetch_with_curl"
    with patch.object(fetcher, target, AsyncMock(side_effect=error)), patch.object(fetcher.settings, "session_warming", False), pytest.raises(type(error)):
        await fetcher.fetch_page("https://example.com/", proxy_pool=pool, wait_for_js=via_browser, browser_pool=AsyncMock() if via_browser else None)
    assert pool._entries[0].ok is ok
