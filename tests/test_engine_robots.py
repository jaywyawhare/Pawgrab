import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.engine.robots import clear_cache, is_allowed


@pytest.fixture(autouse=True)
def _clear_robots_cache():
    clear_cache()
    yield
    clear_cache()


async def test_allowed_when_robots_disabled():
    with patch("pawgrab.engine.robots.settings") as mock_settings:
        mock_settings.respect_robots = False
        assert await is_allowed("https://example.com/secret") is True


async def test_allowed_when_robots_fetch_fails():
    with patch("pawgrab.engine.robots.settings") as mock_settings:
        mock_settings.respect_robots = True
        mock_settings.robots_cache_ttl = 3600
        with patch("pawgrab.engine.robots._fetch_robots", new_callable=AsyncMock, return_value=None):
            assert await is_allowed("https://example.com/page") is True


async def test_blocked_by_robots():
    from protego import Protego

    robots = Protego.parse("User-agent: Pawgrab\nDisallow: /private/")
    with patch("pawgrab.engine.robots.settings") as mock_settings:
        mock_settings.respect_robots = True
        mock_settings.robots_cache_ttl = 3600
        with patch("pawgrab.engine.robots._fetch_robots", new_callable=AsyncMock, return_value=robots):
            assert await is_allowed("https://example.com/private/page") is False
            assert await is_allowed("https://example.com/public/page") is True


async def test_cache_backoff_for_failures():
    with patch("pawgrab.engine.robots.settings") as mock_settings:
        mock_settings.respect_robots = True
        mock_settings.robots_cache_ttl = 3600
        with patch("pawgrab.engine.robots._fetch_robots", new_callable=AsyncMock, return_value=None) as mock_fetch:
            await is_allowed("https://example.com/page")
            assert mock_fetch.call_count == 1

            await is_allowed("https://example.com/other")
            assert mock_fetch.call_count == 1


async def test_slow_robots_fetch_survives_the_caller_that_timed_out():
    """Each cancelled caller used to restart the fetch, so no request ever got past it."""
    from pawgrab.engine import robots

    calls = 0

    async def slow(base):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)

    with patch.object(robots, "_fetch_robots", slow):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await is_allowed("https://slow.example/a")
        assert await is_allowed("https://slow.example/b") is True
    assert calls == 1 and not robots._inflight
