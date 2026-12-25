from __future__ import annotations

import asyncio
import re
import time
from functools import lru_cache
from pathlib import Path

import structlog

logger = structlog.get_logger()
_PASS_INTERVAL_S = 0.35
_FRAME_TIMEOUT_S = 1.5
_PASS_TIMEOUT_S = 4.0
_MAX_FRAMES = 10
_CONSENT_FRAME_RE = re.compile(r"consent|cookie|privacy|cmp|sp_message|trustarc|truste|didomi|gdpr", re.I)
WALL_WARNING = "An overlay that asks for a login, payment or age check was left in place"


@lru_cache(maxsize=1)
def _script() -> str:
    return Path(__file__).with_name("overlays.js").read_text(encoding="utf-8")


async def _run(frame, seconds: float, mode: str, *, strict: bool = False, keep: tuple[str, ...] = ()):
    options = {"mode": mode, "strict": strict, "keep": list(keep), "budget": seconds * 700}
    return await asyncio.wait_for(frame.evaluate(_script(), options), seconds)


async def _decline_in_frame(frame, seconds: float) -> bool:
    try:
        async with asyncio.timeout(seconds):
            outcome = await _run(frame, seconds, "frame")
            if outcome == "wall":
                element = await frame.frame_element()
                await element.evaluate("el => el.setAttribute('data-consent-wall', '')")
            return outcome == "declined"
    except Exception as exc:
        logger.debug("consent_frame_skipped", error=type(exc).__name__)
        return False


async def _decline_in_frames(page, seconds: float) -> bool:
    """Decline consent dialogs served in frames, marking those that offer only consent or payment."""
    frames = [f for f in page.frames if f != page.main_frame and _CONSENT_FRAME_RE.search(f"{f.name} {f.url}")][:_MAX_FRAMES]
    return any(await asyncio.gather(*(_decline_in_frame(f, seconds) for f in frames)))


async def dismiss_overlays(page, seconds: float, *, patience: int = 1, strict: bool = False, keep: tuple[str, ...] = ()) -> bool:
    """Decline consent banners and close popups until none are left.
    @param patience int - quiet passes to see before giving up on late popups
    @param strict bool - leave dialogs that are neither consent nor promotion, such as one an action opened
    @param keep tuple - CSS selectors of elements the caller wants, never removed
    @return bool - whether a login, payment or age wall was left in place
    """
    deadline = time.monotonic() + seconds
    quiet, walls = 0, 0
    while (left := deadline - time.monotonic()) > 0:
        acted = await _decline_in_frames(page, min(left, _FRAME_TIMEOUT_S))
        if acted:
            await asyncio.sleep(_PASS_INTERVAL_S)
        try:
            outcome = await _run(page, min(left, _PASS_TIMEOUT_S), "page", strict=strict, keep=keep)
            acted |= outcome["acted"] > 0
            walls = outcome["walls"]
        except Exception as exc:
            logger.debug("overlay_pass_failed", error=type(exc).__name__)
        quiet = 0 if acted else quiet + 1
        if quiet >= patience:
            break
        await asyncio.sleep(_PASS_INTERVAL_S)
    return walls > 0


async def remove_dismissed(page) -> None:
    """Delete the overlays that ``dismiss_overlays`` hid, so their text is not read as content."""
    try:
        await _run(page, _PASS_TIMEOUT_S, "remove")
    except Exception as exc:
        logger.debug("overlay_removal_failed", error=type(exc).__name__)
