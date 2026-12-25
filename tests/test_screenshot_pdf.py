import asyncio
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from pawgrab.engine.fetcher import FetchResult, _fetch_with_browser
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.models.render import RenderOptions
from pawgrab.models.scrape import ScrapeRequest, ScrapeResponse


def _pool(html="<html><body>Hello</body></html>", **captures):
    page = AsyncMock(url="https://example.com", context=MagicMock(), **captures)
    page.content.return_value = html
    page.goto.return_value = MagicMock(status=200, headers={})
    return AsyncMock(acquire=AsyncMock(return_value=page)), page


async def _render(pool, **options):
    with patch("pawgrab.engine.fetcher.detect_challenge", return_value=MagicMock(detected=False)):
        return await _fetch_with_browser("https://example.com", pool=pool, **options)


async def test_screenshot_capture():
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    pool, page = _pool(screenshot=AsyncMock(return_value=fake_png))
    result = await _render(pool, capture_screenshot=True, screenshot_fullpage=True)
    assert result.screenshot_bytes == fake_png
    page.screenshot.assert_called_once_with(full_page=True, timeout=ANY)
    assert result.pdf_bytes is None


async def test_only_a_missing_image_keeps_a_page_out_of_the_cache():
    render = RenderOptions(screenshot_options={})
    size = AsyncMock(return_value=[1000, 60_000])
    pool, _ = _pool(screenshot=AsyncMock(return_value=b"png"), evaluate=size)
    cut = await _render(pool, capture_screenshot=True, render=render)
    assert "first 40000" in cut.action_warnings[0] and not cut.incomplete
    pool, _ = _pool(screenshot=AsyncMock(side_effect=RuntimeError), evaluate=size)
    assert (await _render(pool, capture_screenshot=True, render=render)).incomplete


async def test_time_spent_opening_a_page_counts_against_the_timeout():
    async def _slowly():
        await asyncio.sleep(0.5)
        return page

    pool, page = _pool()
    pool.acquire = _slowly
    await _render(pool, timeout=2_000)
    assert page.goto.await_args.kwargs["timeout"] <= 1_500


async def test_monitored_screenshots_of_different_areas_are_not_compared(monkeypatch):
    filed = []
    page = FetchResult("<p>Hello</p>", 200, "https://example.com/", used_browser=True, screenshot_bytes=b"png")
    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", AsyncMock(return_value=page))
    monkeypatch.setattr("pawgrab.engine.scrape_service.compare_screenshots", AsyncMock(side_effect=lambda key, *_, **__: filed.append(key)))
    phone = RenderOptions(mobile=True)
    for options in ({}, {"screenshot_fullpage": False}, {"render": phone}, {"render": phone, "screenshot_fullpage": False}):
        await scrape_url("https://example.com/", screenshot=True, monitor=True, save=False, **options)
    assert filed[0] == "https://example.com/" and len(set(filed)) == 4


async def test_pdf_capture():
    fake_pdf = b"%PDF-1.4" + b"\x00" * 100
    pool, page = _pool(pdf=AsyncMock(return_value=fake_pdf))
    result = await _render(pool, capture_pdf=True)
    assert result.pdf_bytes == fake_pdf
    page.pdf.assert_called_once()
    assert result.screenshot_bytes is None


async def test_screenshot_failure_graceful():
    pool, _ = _pool("<html></html>", screenshot=AsyncMock(side_effect=Exception("GPU error")))
    result = await _render(pool, capture_screenshot=True)
    assert result.screenshot_bytes is None
    assert result.html == "<html></html>"


async def test_scrape_request_screenshot_fields():
    req = ScrapeRequest(
        url="https://example.com",
        screenshot=True,
        screenshot_fullpage=False,
        pdf=True,
    )
    assert req.screenshot is True
    assert req.screenshot_fullpage is False
    assert req.pdf is True


async def test_scrape_response_base64_fields():
    resp = ScrapeResponse(
        success=True,
        url="https://example.com",
        screenshot_base64="aGVsbG8=",
        pdf_base64="d29ybGQ=",
    )
    assert resp.screenshot_base64 == "aGVsbG8="
    assert resp.pdf_base64 == "d29ybGQ="


async def test_browser_unavailable_returns_503(client):
    with patch("pawgrab.dependencies.get_browser_pool", side_effect=Exception("no browser")):
        resp = await client.post(
            "/scrape",
            json={
                "url": "https://example.com",
                "screenshot": True,
            },
        )
    assert resp.status_code == 503
    data = resp.json()
    assert "Browser pool" in data["error"]
    assert data["code"] == "browser_unavailable"
