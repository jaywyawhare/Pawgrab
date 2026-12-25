from __future__ import annotations

import asyncio
import time
from weakref import WeakKeyDictionary

import structlog

from pawgrab.models.render import MAX_IMAGE_SIDES, MAX_SCREENSHOT_PIXELS, PdfOptions, RenderOptions

logger = structlog.get_logger()
_LOAD_STAGES = (("domcontentloaded", 15_000), ("load", 10_000), ("networkidle", 8_000))
_CAPTURE_TIMEOUT_MS = 15_000
_READ_RESERVE_MS = 1_500
_PAGE_SIZE_JS = """
() => {
    const root = document.documentElement, body = document.body || root;
    return [Math.max(root.scrollWidth, body.scrollWidth, innerWidth), Math.max(root.scrollHeight, body.scrollHeight, innerHeight)];
}
"""


_front_locks: WeakKeyDictionary[object, asyncio.Lock] = WeakKeyDictionary()


def reserve_ms(timeout: int) -> int:
    """Part of a timeout that waiting must leave for reading the page."""
    return min(4_000, timeout // 3)


def load_stages(options: RenderOptions, timeout: int) -> list[tuple[str, int]]:
    """Load states to wait for, each with the most milliseconds to spend on it."""
    names = [name for name, _ in _LOAD_STAGES]
    if options.wait_until:
        return [(name, timeout) for name in names[: names.index(options.wait_until) + 1]]
    return list(_LOAD_STAGES[:2] if options.wait_for_selector else _LOAD_STAGES)


async def wait_for_visible(page, selector: str, timeout: int) -> str | None:
    """Wait for a visible element.
    @param timeout int - milliseconds
    @return str | None - a warning when none appeared
    """
    try:
        await page.locator(f"css={selector}").locator("visible=true").first.wait_for(timeout=max(timeout, 1))
    except Exception as exc:
        logger.info("wait_for_selector_failed", error=type(exc).__name__)
        return f"wait_for_selector: no visible element matched {selector!r} in time"
    return None


async def take_screenshot(page, options: RenderOptions, *, full_page: bool, deadline: float) -> tuple[bytes | None, str | None]:
    """Capture the page, an element or a rectangle.
    @param deadline float - monotonic time to be done by
    @return tuple - image bytes and a warning, either of which may be None
    """
    async with _front_locks.setdefault(page.context, asyncio.Lock()):
        timeout = max(1_000, min(_CAPTURE_TIMEOUT_MS, (deadline - time.monotonic()) * 1000 - _READ_RESERVE_MS))
        await _bring_to_front(page)
        image, warning = await _capture_image(page, options, full_page=full_page, timeout=timeout)
    return (image, warning) if image else (None, warning or "Screenshot failed: the browser returned an empty image")


async def _bring_to_front(page) -> None:
    """Show the page's tab: Chromium does not paint the other tabs of a window, and pooled pages share one."""
    try:
        await page.bring_to_front()
    except Exception as exc:
        logger.debug("bring_to_front_failed", error=str(exc))


async def _capture_image(page, options: RenderOptions, *, full_page: bool, timeout: float) -> tuple[bytes | None, str | None]:
    shot = options.screenshot_options
    image = shot.format if shot else "png"
    kwargs: dict = {"type": image, "scale": "css", "timeout": timeout}
    if shot and shot.quality is not None:
        kwargs["quality"] = shot.quality
    if shot and shot.settle_animations:
        kwargs["animations"] = "disabled"
    side = MAX_IMAGE_SIDES.get(image, MAX_SCREENSHOT_PIXELS)
    warning = None
    try:
        if not (shot or options.viewport or options.mobile):
            return await page.screenshot(full_page=full_page, timeout=timeout), None
        if shot and shot.selector:
            target = page.locator(f"css={shot.selector}").locator("visible=true").first
            if not await target.count():
                return None, f"Screenshot not taken: no visible element matches {shot.selector!r}"
            box = await target.bounding_box(timeout=timeout)
            if not box or box["width"] * box["height"] > MAX_SCREENSHOT_PIXELS or max(box["width"], box["height"]) > side:
                return None, f"Screenshot not taken: the element matching {shot.selector!r} is too large"
            return await target.screenshot(**kwargs), None
        width, height = await page.evaluate(_PAGE_SIZE_JS)
        if shot and shot.clip:
            clip = shot.clip
            if clip.x >= width or clip.y >= height:
                return None, f"Screenshot not taken: the clip starts outside the {width}x{height} page"
            return await page.screenshot(full_page=True, clip=clip.model_dump(), **kwargs), None
        widest = min(width, side)
        tallest = min(MAX_SCREENSHOT_PIXELS // widest, side)
        if full_page and (height > tallest or width > widest):
            kwargs["clip"] = {"x": 0, "y": 0, "width": widest, "height": min(height, tallest)}
            shown = f"{tallest} of {height} pixels" if height > tallest else f"{widest} of {width} pixels across"
            warning = f"The screenshot shows the first {shown} of the page"
        return await page.screenshot(full_page=full_page, **kwargs), warning
    except Exception as exc:
        logger.warning("screenshot_failed", error=str(exc))
        return None, f"Screenshot failed: {type(exc).__name__}"


async def print_pdf(page, options: PdfOptions | None) -> tuple[bytes | None, str | None]:
    """Print the page to PDF.
    @return tuple - document bytes and a warning, one of which is None
    """
    try:
        return await page.pdf(**(options.model_dump() if options else {})), None
    except Exception as exc:
        logger.warning("pdf_capture_failed", error=str(exc))
        return None, f"PDF capture failed: {type(exc).__name__}"
