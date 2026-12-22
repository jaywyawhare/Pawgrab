import asyncio

import pytest

from pawgrab.engine.iframes import content_frames, inline_content_iframes

NAV = "".join(f"<li><a href='/s{i}'>Section {i}</a></li>" for i in range(60))
SHELL = (
    f"<html><body><nav><ul>{NAV}</ul></nav><main><h1>Case 5172</h1><iframe src='/doc?iframe=true'></iframe><iframe src='https://ads.example.net/x'></iframe></main></body></html>"
)
REASON = "<p>The appeal is allowed because the claimed process is not patentable subject matter.</p>"
JUDGMENT = "<html><body><h2>Reasons for judgment</h2>" + REASON * 30 + "</body></html>"


def test_content_frames_keeps_only_same_site():
    assert content_frames(SHELL, "https://court.example.ca/case/5172") == ["https://court.example.ca/doc?iframe=true"]


async def test_inlines_frame_into_thin_shell():
    async def fetch(url, timeout):
        assert url == "https://court.example.ca/doc?iframe=true"
        return JUDGMENT

    out = await inline_content_iframes(SHELL, "https://court.example.ca/case/5172", fetch, 10_000)
    assert "Reasons for judgment" in out
    assert "ads.example.net" in out


async def test_leaves_rich_pages_alone():
    rich = SHELL.replace("<h1>Case 5172</h1>", "<h1>Case</h1>" + "<p>" + "This page already has plenty of real prose content to read here. " * 40 + "</p>")

    async def fetch(url, timeout):
        raise AssertionError("should not fetch frames for a page with real content")

    assert await inline_content_iframes(rich, "https://court.example.ca/case/5172", fetch, 10_000) == rich


async def test_cancelled_scrape_stops_its_frame_fetches():
    stopped = asyncio.Event()

    async def fetch(url, timeout):
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()

    html = "<html><body><iframe src='/doc.html'></iframe></body></html>"
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await inline_content_iframes(html, "https://a.com/", fetch, 10_000)
    await asyncio.wait_for(stopped.wait(), 1)
