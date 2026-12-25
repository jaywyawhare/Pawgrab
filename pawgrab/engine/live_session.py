from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import structlog
from lxml import etree
from lxml import html as lxml_html

from pawgrab.config import settings
from pawgrab.engine import access, api_keys, profiles
from pawgrab.engine.actions import run_actions
from pawgrab.engine.browser import KeyRequestGuard, assert_public_page, goto_public
from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.converter import html_to_markdown, html_to_text
from pawgrab.models.scrape import PageAction
from pawgrab.utils.text import drop_tags, parse_html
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
_ACTION_GRACE_S = 5.0
_REAP_INTERVAL_S = 5.0
_SAVE_TIMEOUT_S = 15.0
_PROFILE_LOCK_S = 300
_BLANK = "about:blank"


class CapacityError(RuntimeError):
    pass


async def _render_formats(page, url: str, formats: list[str]) -> dict:
    """Render the live page's current DOM in the requested formats."""
    if page.url == _BLANK:
        return {"current_url": _BLANK}
    html = await page.content()
    await _assert_public(page)
    return {**await asyncio.to_thread(_render_html, html, url, formats), "current_url": page.url}


def _render_html(html: str, url: str, formats: list[str]) -> dict:
    out: dict = {}
    cleaned = extract_content(html, url=url)
    if "html" in formats:
        out["html"] = html
    if "markdown" in formats or not formats:
        out["markdown"] = html_to_markdown(cleaned.content_html)
    if "text" in formats:
        out["text"] = html_to_text(cleaned.content_html)
    out["title"] = cleaned.title or ""
    return out


async def _assert_public(page, response=None) -> None:
    """Refuse a page, or a frame in it, that ended up on a private address or left the web."""
    for frame in getattr(page, "frames", None) or [page]:
        if urlsplit(frame.url).scheme not in ("http", "https", "", "about", "data", "blob", "chrome-error"):
            raise SSRFError(f"URL blocked (non-HTTP target): {frame.url}")
    await assert_public_page(page, response)


def _idle_ttl(rec: dict) -> int:
    return settings.live_session_ttl if rec["idle_ttl"] is None else rec["idle_ttl"]


def _reap() -> None:
    """Drop sessions that are idle past their TTL, at the end of their lifetime, or whose page has died."""
    now = time.time()
    for sid, rec in list(_LIVE.items()):
        idle = not rec["busy"] and now - rec["last_used"] > _idle_ttl(rec)
        if idle or now > rec["expires"] or getattr(rec["page"], "is_closed", bool)():
            _LIVE.pop(sid, None)
            with access.acting_as(rec["key"]):
                task = asyncio.create_task(_close_page(rec))
            _closing.add(task)
            task.add_done_callback(_closing.discard)


async def _reap_forever() -> None:
    while _LIVE:
        await asyncio.sleep(_REAP_INTERVAL_S)
        _reap()
        await _renew_profile_locks()


async def _renew_profile_locks() -> None:
    """Hold on to the profiles of open sessions; the locks lapse soon after a crash."""
    for rec in list(_LIVE.values()):
        if rec["profile_lock"]:
            try:
                with access.acting_as(rec["key"]):
                    await profiles.renew(rec["profile"], rec["profile_lock"], _PROFILE_LOCK_S)
            except Exception as exc:
                logger.warning("profile_lock_not_renewed", profile=rec["profile"], error=str(exc))


async def _close_page(rec: dict, *, save: bool = True) -> None:
    """Save the session's profile if it has one to save, then free the page."""
    try:
        if rec["profile_lock"] and save:
            async with asyncio.timeout(_SAVE_TIMEOUT_S):
                if rec["key"] is None or await api_keys.get(rec["key"].id):
                    await profiles.save(rec["profile"], await rec["page"].context.storage_state(), rec["profile_lock"])
                    rec["profile_saved"] = True
    except Exception as exc:
        logger.warning("live_session_profile_not_saved", profile=rec["profile"], error=str(exc) or type(exc).__name__)
    finally:
        try:
            await rec["pool"].release_isolated_page(rec["page"])
        except Exception as exc:
            logger.debug("live_session_release_failed", error=str(exc))
        await _unlock_profile(rec["profile"], rec["profile_lock"])


async def _unlock_profile(profile: str | None, token: str | None) -> None:
    if token:
        try:
            await profiles.unlock(profile, token)
        except Exception as exc:
            logger.warning("profile_unlock_failed", profile=profile, error=str(exc))


async def _open(pool, page, url: str, timeout: int) -> None:
    """Load a URL in a live page, refusing private targets."""
    await assert_public_url(url)
    response = await goto_public(page, url, timeout=min(timeout, settings.max_timeout), wait_until="domcontentloaded")
    await _assert_public(page, None if getattr(pool, "filters_egress", False) else response)


async def start(
    pool,
    url: str | None,
    timeout: int,
    formats: list[str],
    *,
    ttl: int | None = None,
    idle_ttl: int | None = None,
    profile: str | None = None,
    save_profile: bool = False,
) -> tuple[str, dict]:
    """Open a live page and keep it; the caller checks robots.txt and rate limits first.
    @param url str - None opens a blank page
    @param ttl int - seconds until the session ends however busy it is, capped by PAWGRAB_LIVE_SESSION_MAX_LIFETIME
    @param save_profile bool - write cookies and local storage back to the profile when the session ends
    @return tuple - session id and rendered formats
    """
    global _opening, _reaper
    if url is not None:
        await assert_public_url(url)
    _reap()
    if len(_LIVE) + _opening >= settings.live_session_max:
        raise CapacityError("live session capacity reached")
    _opening += 1
    lifetime = min(ttl or settings.live_session_max_lifetime, settings.live_session_max_lifetime)
    page = profile_lock = None
    try:
        if save_profile:
            profile_lock = await profiles.lock(profile, _PROFILE_LOCK_S)
        state = await profiles.load(profile, missing_ok=save_profile) if profile else None
        page = await pool.new_isolated_page(**({"storage_state": state} if state else {}))
        guard = await KeyRequestGuard.attach(page, private=True)
        if url is not None:
            await _open(pool, page, url, timeout)
        async with asyncio.timeout(_RENDER_TIMEOUT_S):
            rendered = await _render_formats(page, url, formats)
    except BaseException:
        if page is not None:
            await pool.release_isolated_page(page)
        await _unlock_profile(profile, profile_lock)
        raise
    finally:
        _opening -= 1
    scrape_id = uuid.uuid4().hex[:16]
    now = time.time()
    _LIVE[scrape_id] = {
        "page": page,
        "pool": pool,
        "url": url,
        "created": now,
        "last_used": now,
        "expires": now + lifetime,
        "idle_ttl": idle_ttl,
        "lock": asyncio.Lock(),
        "busy": 0,
        "owner": access.owner_id(),
        "key": access.current(),
        "guard": guard,
        "profile": profile,
        "profile_lock": profile_lock,
        "profile_saved": False,
    }
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap_forever())
    logger.info("live_session_started", scrape_id=scrape_id, url=redact_url_creds(url or _BLANK), profile=profile)
    return scrape_id, rendered


def _get(scrape_id: str) -> dict | None:
    _reap()
    rec = _LIVE.get(scrape_id)
    if rec and not access.owns(rec.get("owner")):
        return None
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
        await end(scrape_id, save=False)
        raise
    except Exception:
        if scrape_id not in _LIVE:
            raise KeyError(scrape_id) from None
        raise
    finally:
        rec["busy"] -= 1
        rec["last_used"] = time.time()


async def _run(rec: dict, actions: list, timeout: int, formats: list[str]) -> dict:
    timeout = min(timeout, settings.max_timeout)
    if rec["guard"]:
        rec["guard"].before_actions(actions)
    async with asyncio.timeout(timeout / 1000 + _ACTION_GRACE_S):
        warnings = await run_actions(rec["page"], actions, timeout)
    async with asyncio.timeout(_RENDER_TIMEOUT_S):
        rendered = await _render_formats(rec["page"], rec["page"].url or rec["url"], formats)
    return {**rendered, "action_warnings": warnings}


async def interact_code(scrape_id: str, actions: list, timeout: int, formats: list[str], url: str | None = None) -> dict:
    """Run page actions on a live page and render it again.
    @param url str - page to open first
    """
    async with _use(scrape_id) as rec:
        if url:
            await _open(rec["pool"], rec["page"], url, timeout)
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
    drop_tags(tree, "script", "style", "noscript", "template", "svg", "head", etree.Comment)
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


async def interact_ai(scrape_id: str, prompt: str, timeout: int, formats: list[str], url: str | None = None) -> dict:
    """Let the LLM turn a prompt into page actions, run them and render the page again.
    @param url str - page to open first
    """
    from pawgrab.ai.extractor import get_provider

    async with _use(scrape_id) as rec:
        if url:
            await _open(rec["pool"], rec["page"], url, timeout)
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
        await end(scrape_id, save=False)
        raise
    return png


async def end(scrape_id: str, *, save: bool = True) -> dict | None:
    """Close a live session, saving its profile when it was opened to do so.
    @return dict | None - what was closed, or None when it did not exist
    """
    if not access.owns(_LIVE.get(scrape_id, {}).get("owner")):
        return None
    rec = _LIVE.pop(scrape_id, None)
    if rec is None:
        return None
    with access.acting_as(rec["key"]):
        await _close_page(rec, save=save)
    logger.info("live_session_closed", scrape_id=scrape_id)
    return rec


async def end_all_of(owner: str) -> None:
    """Close the live sessions of a revoked API key without saving their profiles."""
    await asyncio.gather(*(end(sid, save=False) for sid, rec in list(_LIVE.items()) if rec["owner"] == owner))


async def close(scrape_id: str) -> bool:
    """Close a live session; False when it did not exist."""
    return await end(scrape_id) is not None


def _describe(scrape_id: str, rec: dict) -> dict:
    return {
        "id": scrape_id,
        "current_url": redact_url_creds(rec["page"].url),
        "created_at": int(rec["created"]),
        "last_used_at": int(rec["last_used"]),
        "expires_at": int(rec["expires"]),
        "idle_ttl": _idle_ttl(rec),
        "busy": bool(rec["busy"]),
        "profile": rec["profile"],
        "save_profile": bool(rec["profile_lock"]),
    }


def describe(scrape_id: str) -> dict:
    """State of an open session, without counting as use of it."""
    _reap()
    rec = _LIVE[scrape_id]
    if not access.owns(rec["owner"]):
        raise KeyError(scrape_id)
    return _describe(scrape_id, rec)


def listing() -> list[dict]:
    """The caller's open sessions, newest first."""
    _reap()
    return [_describe(sid, rec) for sid, rec in reversed(_LIVE.items()) if access.owns(rec["owner"])]


def exists(scrape_id: str) -> bool:
    return _get(scrape_id) is not None


async def close_all() -> None:
    """Close every live session at shutdown."""
    if _reaper is not None:
        _reaper.cancel()
    await asyncio.gather(*(close(sid) for sid in list(_LIVE)))
    if _closing:
        await asyncio.wait(_closing, timeout=5)
