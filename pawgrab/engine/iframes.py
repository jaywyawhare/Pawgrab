from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

from lxml import html as lxml_html

from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.converter import convert
from pawgrab.models.common import OutputFormat
from pawgrab.utils.text import parse_html
from pawgrab.utils.url_safety import site_of

THIN_MAIN_WORDS = 200
MAX_FRAMES = 2
MIN_BUDGET_MS = 2_000


def content_frames(html: str, base_url: str) -> list[str]:
    """Same-site iframe URLs worth inlining, in document order."""
    if "<iframe" not in html.lower():
        return []
    try:
        tree = parse_html(html)
    except Exception:
        return []
    site = site_of(urlsplit(base_url).hostname or "")
    out: list[str] = []
    for el in tree.iter("iframe"):
        src = (el.get("src") or "").strip()
        if not src or src.startswith(("about:", "javascript:", "data:")):
            continue
        absolute = urljoin(base_url, src)
        u = urlsplit(absolute)
        if u.scheme in ("http", "https") and site_of(u.hostname or "") == site and absolute not in out:
            out.append(absolute)
    return out[:MAX_FRAMES]


def _main_words(html: str, url: str) -> int:
    """Words of the main content on lines of 8 or more words, so that menus do not count."""
    try:
        text = convert(extract_content(html, url=url).content_html, OutputFormat.TEXT)
    except Exception:
        return 0
    return sum(n for n in (len(line.split()) for line in text.splitlines()) if n >= 8)


def _splice(html: str, base_url: str, bodies: dict[str, str]) -> str:
    tree = parse_html(html)
    for el in list(tree.iter("iframe")):
        absolute = urljoin(base_url, (el.get("src") or "").strip())
        body = bodies.get(absolute)
        if not body:
            continue
        try:
            frame = parse_html(body)
        except Exception:
            continue
        frame_body = frame.find(".//body")
        wrapper = lxml_html.Element("div", {"data-original-tag": "iframe", "data-src": absolute})
        for child in list(frame_body if frame_body is not None else frame):
            wrapper.append(child)
        el.getparent().replace(el, wrapper)
    return lxml_html.tostring(tree, encoding="unicode")


async def inline_content_iframes(
    html: str,
    url: str,
    fetch: Callable[[str, int], Awaitable[str | None]],
    budget_ms: int,
) -> str:
    """Put same-site iframes into a page whose own content is thin.
    @param fetch Callable - returns a frame's HTML, or None, given its URL and a timeout in ms
    """
    if budget_ms < MIN_BUDGET_MS:
        return html
    frames = content_frames(html, url)
    if not frames or _main_words(html, url) >= THIN_MAIN_WORDS:
        return html
    tasks = [asyncio.ensure_future(fetch(f, budget_ms)) for f in frames]
    done: set[asyncio.Future] = set()
    try:
        done, _ = await asyncio.wait(tasks, timeout=budget_ms / 1000)
    finally:
        for t in tasks:
            if t not in done:
                t.cancel()
                t.add_done_callback(lambda x: x.cancelled() or x.exception())
    bodies = {f: t.result() for f, t in zip(frames, tasks, strict=True) if t in done and not t.exception() and t.result()}
    if not bodies:
        return html
    try:
        return _splice(html, url, bodies)
    except Exception:
        return html
