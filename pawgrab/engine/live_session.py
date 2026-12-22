from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import structlog
from lxml import html as lxml_html

from pawgrab.config import settings
from pawgrab.engine.actions import run_actions
from pawgrab.engine.browser import assert_public_server, goto_public
from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.converter import html_to_markdown
from pawgrab.models.scrape import PageAction
from pawgrab.utils.text import parse_html
from pawgrab.utils.url_safety import SSRFError, assert_public_url, redact_url_creds

logger = structlog.get_logger()

_LIVE: dict[str, dict] = {}
_opening = 0
_reaper: asyncio.Task | None = None
_closing: set[asyncio.Task] = set()

_MAX_AI_ACTIONS = 20
_MAX_AI_WAIT_MS = 10_000
_AI_HTML_CHARS = 40_000
_RENDER_TIMEOUT_S = 30.0


async def _render_formats(page, url: str, formats: list[str]) -> dict:
    """Render the live page's current DOM in the requested formats."""
    html = await page.content()
    await _assert_public(page)
    return {**await asyncio.to_thread(_render_html, html, url, formats), "current_url": page.url}


def _render_html(html: str, url: str, formats: list[str]) -> dict:
    out: dict = {}
    cleaned = extract_content(html, url=url)
    markdown = html_to_markdown(cleaned.content_html)
    if "html" in formats:
        out["html"] = html
    if "markdown" in formats or not formats:
        out["markdown"] = markdown
    if "text" in formats:
        out["text"] = markdown
    out["title"] = cleaned.title or ""
    return out


async def _assert_public(page, response=None) -> None:
    """Refuse a page, or a frame in it, that ended up on a private address."""
    for frame in getattr(page, "frames", None) or [page]:
        scheme = urlsplit(frame.url).scheme
        if scheme in ("http", "https"):
            await assert_public_url(frame.url)
        elif scheme not in ("", "about", "data", "blob", "chrome-error"):
            raise SSRFError(f"URL blocked (non-HTTP target): {frame.url}")
    if response is not None:
        await assert_public_server(response, page.url)


def _reap() -> None:
    """Drop sessions that are idle past their TTL or whose page has died."""
    now = time.time()
    for sid, rec in list(_LIVE.items()):
        expired = not rec["busy"] and now - rec["last_used"] > settings.live_session_ttl
        if expired or getattr(rec["page"], "is_closed", bool)():
            _LIVE.pop(sid, None)
            task = asyncio.create_task(_close_page(rec))
            _closing.add(task)
            task.add_done_callback(_closing.discard)


async def _reap_forever() -> None:
    while _LIVE:
        await asyncio.sleep(min(settings.live_session_ttl / 2 + 1, 30))
        _reap()


async def _close_page(rec: dict) -> None:
    try:
        await rec["pool"].release_isolated_page(rec["page"])
    except Exception as exc:
        logger.debug("live_session_release_failed", error=str(exc))


async def start(pool, url: str, timeout: int, formats: list[str]) -> tuple[str, dict]:
    """Open a live page and keep it; the caller checks robots.txt and rate limits first.
    @return tuple - session id and rendered formats
    """
    global _opening, _reaper
    if urlsplit(url).scheme not in ("http", "https"):
        raise SSRFError(f"URL blocked (non-HTTP target): {url}")
    await assert_public_url(url)
    _reap()
    if len(_LIVE) + _opening >= settings.live_session_max:
        raise RuntimeError("live session capacity reached")
    _opening += 1
    page = None
    try:
        page = await pool.new_isolated_page()
        timeout = min(timeout, settings.max_timeout)
        response = await goto_public(page, url, timeout=timeout, wait_until="domcontentloaded")
        await _assert_public(page, None if getattr(pool, "filters_egress", False) else response)
        async with asyncio.timeout(_RENDER_TIMEOUT_S):
            rendered = await _render_formats(page, url, formats)
    except BaseException:
        if page is not None:
            await pool.release_isolated_page(page)
        raise
    finally:
        _opening -= 1
    scrape_id = uuid.uuid4().hex[:16]
    now = time.time()
    _LIVE[scrape_id] = {"page": page, "pool": pool, "url": url, "created": now, "last_used": now, "lock": asyncio.Lock(), "busy": 0}
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap_forever())
    logger.info("live_session_started", scrape_id=scrape_id, url=redact_url_creds(url))
    return scrape_id, rendered


def _get(scrape_id: str) -> dict | None:
    _reap()
    rec = _LIVE.get(scrape_id)
    if rec:
        rec["last_used"] = time.time()
    return rec


@asynccontextmanager
async def _use(scrape_id: str):
    """Hold a session for one interaction: one at a time, and not reaped meanwhile."""
    rec = _get(scrape_id)
    if rec is None:
        raise KeyError(scrape_id)
    rec["busy"] += 1
    try:
        async with rec["lock"]:
            if scrape_id not in _LIVE:
                raise KeyError(scrape_id)
            yield rec
    except SSRFError:
        logger.warning("live_session_blocked_ssrf", scrape_id=scrape_id)
        await close(scrape_id)
        raise
    except Exception:
        if scrape_id not in _LIVE:
            raise KeyError(scrape_id) from None
        raise
    finally:
        rec["busy"] -= 1
        rec["last_used"] = time.time()


async def _run(rec: dict, actions: list, timeout: int, formats: list[str]) -> dict:
    warnings = await run_actions(rec["page"], actions, min(timeout, settings.max_timeout))
    async with asyncio.timeout(_RENDER_TIMEOUT_S):
        rendered = await _render_formats(rec["page"], rec["page"].url or rec["url"], formats)
    return {**rendered, "action_warnings": warnings}


async def interact_code(scrape_id: str, actions: list, timeout: int, formats: list[str]) -> dict:
    """Run page actions on a live page and render it again."""
    async with _use(scrape_id) as rec:
        return await _run(rec, actions, timeout, formats)


_AI_ACTION_TYPES = ["click", "type", "scroll", "wait", "wait_for", "press_key", "select", "hover", "fill_form", "submit_form"]
_ACTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": _AI_ACTION_TYPES},
                    "selector": {"type": ["string", "null"]},
                    "text": {"type": ["string", "null"]},
                    "direction": {"type": ["string", "null"]},
                    "amount": {"type": ["integer", "null"]},
                    "form_data": {"type": ["object", "null"], "description": "fill_form: {selector: value}"},
                },
                "required": ["type"],
            },
        }
    },
    "required": ["actions"],
}


def _page_outline(html: str) -> str:
    """Body markup without scripts, styles and vector art, for the model to read."""
    tree = parse_html(html)
    for el in tree.xpath("//script|//style|//noscript|//template|//svg|//head|//comment()"):
        if el.getparent() is not None:
            el.drop_tree()
    return lxml_html.tostring(tree, encoding="unicode")[:_AI_HTML_CHARS]


def _parse_actions(decision) -> list:
    """Valid actions from the model's plan, without types outside the schema: page text can influence it."""
    raw = decision.get("actions") if isinstance(decision, dict) else None
    actions = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or item.get("type") not in _AI_ACTION_TYPES:
            continue
        try:
            action = PageAction(**item)
        except ValueError:
            continue
        if action.type == "wait":
            action.amount = min(action.amount, _MAX_AI_WAIT_MS)
        actions.append(action)
    return actions[:_MAX_AI_ACTIONS]


async def interact_ai(scrape_id: str, prompt: str, timeout: int, formats: list[str]) -> dict:
    """Let the LLM turn a prompt into page actions, run them and render the page again."""
    from pawgrab.ai.extractor import get_provider

    async with _use(scrape_id) as rec:
        async with asyncio.timeout(_RENDER_TIMEOUT_S):
            html = await rec["page"].content()
        await _assert_public(rec["page"])
        outline = await asyncio.to_thread(_page_outline, html)
        decision = await get_provider().extract(
            outline,
            f"The user wants: {prompt}\nReturn a list of page actions (click/type/scroll/etc.) that accomplish this on the current page. Use CSS selectors visible in the HTML.",
            schema_hint=_ACTIONS_SCHEMA,
        )
        actions = _parse_actions(decision)
        rendered = await _run(rec, actions, timeout, formats)
    rendered["planned_actions"] = [a.model_dump() for a in actions]
    return rendered


async def screenshot(scrape_id: str) -> bytes:
    """PNG screenshot of the live page."""
    rec = _get(scrape_id)
    if rec is None:
        raise KeyError(scrape_id)
    png = await rec["page"].screenshot(type="png")
    try:
        await _assert_public(rec["page"])
    except SSRFError:
        await close(scrape_id)
        raise
    return png


async def close(scrape_id: str) -> bool:
    """Close a live session; False when it did not exist."""
    rec = _LIVE.pop(scrape_id, None)
    if rec is None:
        return False
    await _close_page(rec)
    logger.info("live_session_closed", scrape_id=scrape_id)
    return True


def exists(scrape_id: str) -> bool:
    return _get(scrape_id) is not None


async def close_all() -> None:
    """Close every live session at shutdown."""
    if _reaper is not None:
        _reaper.cancel()
    for sid in list(_LIVE):
        await close(sid)
    if _closing:
        await asyncio.wait(_closing, timeout=5)
