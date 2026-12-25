import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.engine.fetcher import FetchResult, await_within
from pawgrab.engine.scrape_service import build_response, scrape_url
from pawgrab.models.common import OutputFormat


async def test_scrape_url_returns_markdown():
    mock_result = FetchResult(
        html="<html><body><h1>Hello</h1><p>World</p></body></html>",
        status_code=200,
        url="https://example.com",
    )
    with patch("pawgrab.engine.robots.is_allowed", new_callable=AsyncMock, return_value=True):
        with patch("pawgrab.utils.rate_limiter.wait_for_slot", new_callable=AsyncMock):
            with patch("pawgrab.engine.scrape_service.fetch_page", new_callable=AsyncMock, return_value=mock_result):
                resp = await scrape_url("https://example.com", formats=[OutputFormat.MARKDOWN])

    assert resp.success is True
    assert resp.url == "https://example.com"


async def test_scrape_url_blocked_by_robots():
    with patch("pawgrab.engine.robots.is_allowed", new_callable=AsyncMock, return_value=False):
        with pytest.raises(PermissionError):
            await scrape_url("https://example.com")


async def test_scrape_url_includes_metadata():
    mock_result = FetchResult(
        html="<html><head><title>Test</title></head><body><p>Content</p></body></html>",
        status_code=200,
        url="https://example.com",
    )
    with patch("pawgrab.engine.robots.is_allowed", new_callable=AsyncMock, return_value=True):
        with patch("pawgrab.utils.rate_limiter.wait_for_slot", new_callable=AsyncMock):
            with patch("pawgrab.engine.scrape_service.fetch_page", new_callable=AsyncMock, return_value=mock_result):
                resp = await scrape_url(
                    "https://example.com",
                    formats=[OutputFormat.TEXT],
                    include_metadata=True,
                )

    assert resp.metadata is not None
    assert resp.metadata.status_code == 200


async def test_await_within_returns_fallback_without_waiting_for_slow_cancel():
    """A render that ignores cancellation must not hold the response past its budget."""

    async def stubborn():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(2)
            raise

    t0 = time.monotonic()
    assert await await_within(asyncio.ensure_future(stubborn()), 0.2, keep_fallback=True) is None
    assert time.monotonic() - t0 < 1


async def test_scrape_url_enforces_overall_deadline():
    """A fetch that overruns the request timeout (e.g. a long challenge solve) returns promptly."""

    async def slow_fetch(*args, **kwargs):
        await asyncio.sleep(10)

    t0 = time.monotonic()
    with (
        patch("pawgrab.engine.scrape_service.fetch_page", side_effect=slow_fetch),
        patch("pawgrab.engine.scrape_service.guard_url", new_callable=AsyncMock),
        pytest.raises(TimeoutError, match="1500ms"),
    ):
        await scrape_url("https://example.com/slow", formats=[OutputFormat.MARKDOWN], browser_pool=None, proxy_pool=None, timeout=1500, cache_ttl=0)
    assert time.monotonic() - t0 < 3


async def test_scrape_url_still_raises_fetch_errors():
    with (
        patch("pawgrab.engine.scrape_service.fetch_page", new_callable=AsyncMock, side_effect=ConnectionError("dns failed")),
        patch("pawgrab.engine.scrape_service.guard_url", new_callable=AsyncMock),
        pytest.raises(ConnectionError),
    ):
        await scrape_url("https://example.com/x", formats=[OutputFormat.MARKDOWN], browser_pool=None, proxy_pool=None, cache_ttl=0)


async def test_hydration_json_shell_still_renders():
    """Thousands of words in a script payload must not stop the browser render."""
    payload = "<script id='__NEXT_DATA__' type='application/json'>" + '{"t": "' + "word " * 3000 + '"}</script>'
    shell = FetchResult(f"<html><body><div id='app'></div>{payload}</body></html>", 200, "https://shop.example.com/p/1")
    body = "<p>Soft breathable fabric for training sessions.</p>" * 40
    rendered = FetchResult(f"<html><body><main><h1>Tank top</h1>{body}</main></body></html>", 200, shell.url, used_browser=True)

    async def fake_fetch(url, **kwargs):
        return rendered if kwargs.get("wait_for_js") is True else shell

    with (
        patch("pawgrab.engine.scrape_service.fetch_page", side_effect=fake_fetch),
        patch("pawgrab.engine.scrape_service.guard_url", new_callable=AsyncMock),
    ):
        resp = await scrape_url(shell.url, formats=[OutputFormat.MARKDOWN], browser_pool=object(), proxy_pool=None, cache_ttl=0)
    assert "Soft breathable fabric" in (resp.markdown or "")


_ARTICLE = "<html><body><article>" + "<p>The committee published its findings on the river project today.</p>" * 30 + "</article></body></html>"


@pytest.fixture
def _no_guard():
    with patch("pawgrab.engine.scrape_service.guard_url", AsyncMock()):
        yield


async def test_unblocked_retry_wins_over_a_larger_challenge_page(_no_guard):
    """The retry was compared by HTML size, so a big challenge page beat the real one."""
    blocked = FetchResult("<html><script>" + "x" * 50_000 + "</script>Denied</html>", 403, "https://a.com/")
    fetch = AsyncMock(side_effect=[blocked, FetchResult(_ARTICLE, 200, "https://a.com/")])
    with patch("pawgrab.engine.scrape_service.fetch_page", fetch):
        resp = await scrape_url("https://a.com/")
    assert resp.success and "river project" in resp.markdown


async def test_failed_render_does_not_hide_a_404(_no_guard):
    missing = FetchResult("<html><body><p>No such page here.</p></body></html>", 404, "https://a.com/x")
    fetch = AsyncMock(side_effect=[missing, RuntimeError("browser crashed")])
    with patch("pawgrab.engine.scrape_service.fetch_page", fetch):
        resp = await scrape_url("https://a.com/x", browser_pool=object())
    assert resp.metadata.status_code == 404


async def test_deleted_session_is_not_used_by_the_browser(_no_guard):
    fetch = AsyncMock(return_value=FetchResult(_ARTICLE, 200, "https://a.com/"))
    with patch("pawgrab.engine.scrape_service.fetch_page", fetch), patch("pawgrab.engine.sessions.get_session", AsyncMock(return_value=None)):
        resp = await scrape_url("https://a.com/", session_id="gone")
    assert fetch.await_args.kwargs["session_id"] is None
    assert any("expired" in w for w in resp.warnings)


@pytest.mark.parametrize("anonymous", [True, False])
async def test_only_anonymous_cookies_allow_indexing(_no_guard, anonymous):
    fetch = AsyncMock(return_value=FetchResult(_ARTICLE, 200, "https://a.com/"))
    with patch("pawgrab.engine.scrape_service.fetch_page", fetch), patch("pawgrab.engine.index.upsert", AsyncMock()) as upsert:
        await scrape_url("https://a.com/", cookies={"sid": "1"}, anonymous_cookies=anonymous)
    assert upsert.await_count == anonymous


@pytest.mark.parametrize(
    "options,kept,dropped",
    [
        ({"css_selector": "#a"}, ["Alpha"], ["Beta", "Menu"]),
        ({"excluded_selector": "#b"}, ["Alpha", "Menu"], ["Beta"]),
        ({"excluded_tags": ["nav"]}, ["Alpha", "Beta"], ["Menu"]),
        ({}, ["Alpha", "Beta", "Menu"], []),
    ],
)
def test_selectors_apply_to_whole_page_output(options, kept, dropped):
    page = FetchResult("<html><body><nav>Menu</nav><div id='a'>Alpha</div><div id='b'>Beta</div></body></html>", 200, "https://example.com")
    out = build_response(page, formats=[OutputFormat.MARKDOWN, OutputFormat.HTML], include_metadata=False, only_main_content=False, **options)
    for text in (out.markdown, out.html):
        assert all(word in text for word in kept)
        assert not any(word in text for word in dropped)
