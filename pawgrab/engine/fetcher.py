from __future__ import annotations

import asyncio
import html as html_lib
import random
import re
import time
from collections.abc import Awaitable
from dataclasses import KW_ONLY, dataclass
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlparse

import structlog
from curl_cffi import CurlHttpVersion, CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.cookies import CurlMorsel
from curl_cffi.requests.exceptions import DNSError, RequestException, SSLError, TooManyRedirects
from curl_cffi.requests.exceptions import Timeout as CurlTimeout

from pawgrab.config import settings
from pawgrab.engine import captcha_solver
from pawgrab.engine.actions import run_actions
from pawgrab.engine.adblock import block_ad_request, remove_ad_slots
from pawgrab.engine.antibot import (
    ChallengeDetection,
    detect_challenge,
    fallback_impersonate,
    random_referer,
    targets_for_platform,
)
from pawgrab.engine.browser import (
    BLOCKED_MEDIA_TYPES,
    IFRAME_INLINE_JS,
    OVERLAY_REMOVAL_JS,
    SCROLL_TO_BOTTOM_JS,
    SHADOW_DOM_FLATTEN_JS,
    KeyRequestGuard,
    assert_public_page,
    close_quietly,
    goto_public,
    reached_state,
    solve_cloudflare,
)
from pawgrab.engine.capture import load_stages, print_pdf, reserve_ms, take_screenshot, wait_for_visible
from pawgrab.engine.detector import needs_js_rendering
from pawgrab.engine.documents.detect import FORMATS, is_served_document, sniff_binary
from pawgrab.engine.emulation import Emulation
from pawgrab.engine.humanize import human_scroll
from pawgrab.engine.metrics import metrics
from pawgrab.engine.network_capture import ResponseRecorder, redact_headers
from pawgrab.engine.overlays import WALL_WARNING, dismiss_overlays, remove_dismissed
from pawgrab.engine.profiles import ProfilePool
from pawgrab.engine.proxy_pool import ProxyPool
from pawgrab.models.render import RenderOptions
from pawgrab.utils.text import is_text_charset, visible_text
from pawgrab.utils.url_safety import (
    REDIRECT_STATUS,
    SSRFError,
    assert_public_peer,
    assert_public_url,
    get_public,
    is_credential_header,
    redact_url_creds,
    shares_credentials,
    without_credentials,
)

logger = structlog.get_logger()


_BROWSER_SOLVABLE_CHALLENGES = frozenset(
    {
        "cloudflare_js",
        "cloudflare_managed",
        "cloudflare_turnstile",
        "cloudflare_interstitial",
    }
)
_SOLVER_REQUIRED_CHALLENGES = frozenset({"recaptcha", "hcaptcha"})
_COOKIE_SOLVABLE_CHALLENGES = frozenset({"datadome", "imperva", "aws_waf", "perimeterx", "akamai"})


def _is_browser_solvable(challenge) -> bool:
    if not challenge or not challenge.challenge_type:
        return False
    if challenge.challenge_type in _BROWSER_SOLVABLE_CHALLENGES:
        return True
    return challenge.challenge_type in _SOLVER_REQUIRED_CHALLENGES | _COOKIE_SOLVABLE_CHALLENGES and captcha_solver.get_solver().available


async def _backoff(attempt: int) -> None:
    """Wait longer, with jitter, before each further retry."""
    if attempt <= 1:
        return
    delay = min(2 ** (attempt - 1) + random.uniform(0, 1), 10.0)
    await asyncio.sleep(delay)


_BLOCKED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "expect",
        "te",
        "trailer",
        "upgrade",
        "proxy-authorization",
        "proxy-connection",
    }
)


_CONTROL_CHARS_RE = re.compile(r"[\r\n\0]")


def _sanitize_headers(headers: dict[str, str] | None) -> dict[str, str] | None:
    """Drop headers that could enable SSRF or request smuggling."""
    if not headers:
        return headers
    return {k: v for k, v in headers.items() if k.lower() not in _BLOCKED_HEADERS and not _CONTROL_CHARS_RE.search(f"{k}{v}")}


_MAX_BODY_BYTES = 100 * 1024 * 1024
_MAX_SESSIONS = 12
_MAX_HOST_TARGETS = 2000
_MAX_CAPTURE_ENTRIES = 5000
_sessions: dict[str, AsyncSession] = {}
_session_lock = asyncio.Lock()
_host_targets: dict[str, str] = {}
_host_targets_lock = asyncio.Lock()


async def _impersonate_for_host(host: str) -> str:
    """The TLS target pinned to a host, drawn from the platform the browser fallback also claims."""
    async with _host_targets_lock:
        if host not in _host_targets:
            if len(_host_targets) >= _MAX_HOST_TARGETS:
                del _host_targets[next(iter(_host_targets))]
            _host_targets[host] = random.choice(targets_for_platform(settings.fingerprint_platform))
        return _host_targets[host]


async def reset_host_identity(url: str) -> None:
    """Forget a blocked host's TLS target, warm-up and cooldown so the next attempt looks new."""
    netloc = urlparse(url).netloc
    async with _host_targets_lock:
        _host_targets.pop(netloc, None)
    _WARMED_HOSTS.pop(netloc, None)
    _WARM_COOKIES.pop(netloc, None)
    async with _cooldown_lock:
        _HOST_COOLDOWNS.pop(netloc, None)
        _HOST_BLOCK_STREAKS.pop(netloc, None)


async def _get_session(impersonate: str, proxy: str | None = None) -> AsyncSession:
    """The shared session for a TLS target, or a new one when a proxy is given."""
    session_kwargs: dict = {
        "impersonate": impersonate,
        "timeout": settings.max_timeout / 1000,
        "curl_options": {CurlOpt.MAXFILESIZE_LARGE: _MAX_BODY_BYTES},
    }
    if settings.http3:
        session_kwargs["http_version"] = CurlHttpVersion.V3ONLY
    if proxy:
        session_kwargs["proxy"] = proxy
        return AsyncSession(**session_kwargs)

    existing = _sessions.get(impersonate)
    if existing is not None:
        return existing
    async with _session_lock:
        existing = _sessions.get(impersonate)
        if existing is not None:
            return existing
        if len(_sessions) >= _MAX_SESSIONS:
            del _sessions[next(iter(_sessions))]
        session = AsyncSession(**session_kwargs)
        _sessions[impersonate] = session
        return session


def _request_session(base, impersonate: str, proxied: bool):
    """A session with its own cookie jar on the shared connections, so logins never reach other callers."""
    if proxied or not isinstance(base, AsyncSession):
        return base
    kwargs: dict = {"impersonate": impersonate, "timeout": base.timeout, "curl_options": base.curl_options, "async_curl": base.acurl}
    if settings.http3:
        kwargs["http_version"] = CurlHttpVersion.V3ONLY
    return AsyncSession(**kwargs)


def _site_hosts(host: str) -> list[str]:
    """A host with and without ``www.``; IP addresses and single-label names have only one form."""
    bare = host.removeprefix("www.")
    if "." not in bare or ":" in bare or bare.replace(".", "").isdigit():
        return [host]
    return [bare, f"www.{bare}"]


def _seed_cookies(session, url: str, cookies: dict[str, str] | None) -> dict[str, str] | None:
    """Scope caller cookies to the requested site; returns them when the session has no jar."""
    if not cookies or not isinstance(session, AsyncSession):
        return cookies
    hosts = _site_hosts(urlparse(url).hostname or "")
    for name, value in cookies.items():
        secure = urlparse(url).scheme == "https" or name.startswith(("__Secure-", "__Host-"))
        for h in hosts:
            session.cookies.jar.set_cookie(CurlMorsel(name=name, value=value, hostname=h, secure=secure).to_cookiejar_cookie())
    return None


async def close_sessions():
    """Close all shared sessions at shutdown."""
    async with _session_lock:
        for session in _sessions.values():
            await close_quietly(session)
        _sessions.clear()
    async with _host_targets_lock:
        _host_targets.clear()


_WARMED_HOSTS: dict[str, float] = {}
_WARM_COOKIES: dict[str, dict[str, str]] = {}
_WARM_TTL_SECONDS = 900


_RATE_LIMIT_STATUSES = frozenset({429, 503})
_RATE_LIMIT_MAX_RETRIES = 2
_COOLDOWN_BASE_S = 5.0
_COOLDOWN_CAP_S = 120.0
_COOLDOWN_APPLY_CAP_S = 15.0

_HOST_COOLDOWNS: dict[str, float] = {}
_HOST_BLOCK_STREAKS: dict[str, int] = {}
_cooldown_lock = asyncio.Lock()


async def _penalize_host(host: str, retry_after: float | None = None) -> None:
    """Put a host into cooldown after a blocked response, longer each time."""
    async with _cooldown_lock:
        streak = min(_HOST_BLOCK_STREAKS.get(host, 0) + 1, 16)
        _HOST_BLOCK_STREAKS[host] = streak
        seconds = min(_COOLDOWN_BASE_S * (2 ** (streak - 1)), _COOLDOWN_CAP_S)
        if retry_after:
            seconds = max(seconds, min(retry_after, _COOLDOWN_CAP_S))
        until = time.monotonic() + seconds
        if until > _HOST_COOLDOWNS.get(host, 0.0):
            _HOST_COOLDOWNS[host] = until
        while len(_HOST_BLOCK_STREAKS) > _MAX_HOST_TARGETS:
            oldest = next(iter(_HOST_BLOCK_STREAKS))
            del _HOST_BLOCK_STREAKS[oldest]
            _HOST_COOLDOWNS.pop(oldest, None)


async def _reward_host(host: str) -> None:
    """Clear cooldown state after a clean response."""
    async with _cooldown_lock:
        _HOST_BLOCK_STREAKS.pop(host, None)
        _HOST_COOLDOWNS.pop(host, None)


async def _host_cooldown_remaining(host: str) -> float:
    async with _cooldown_lock:
        return max(0.0, _HOST_COOLDOWNS.get(host, 0.0) - time.monotonic())


async def _warm_session(url: str, impersonate: str, proxy: str | None, timeout: float = 10.0) -> dict[str, str]:
    """Visit the site's root before a deep URL, so its anti-bot cookies exist; cached per host."""
    parsed = urlparse(url)
    if parsed.path in ("", "/"):
        return {}
    now = time.monotonic()
    if parsed.netloc in _WARMED_HOSTS and now - _WARMED_HOSTS[parsed.netloc] < _WARM_TTL_SECONDS:
        return dict(_WARM_COOKIES.get(parsed.netloc, {}))
    _WARMED_HOSTS[parsed.netloc] = now
    if len(_WARMED_HOSTS) > _MAX_HOST_TARGETS:
        oldest = min(_WARMED_HOSTS, key=_WARMED_HOSTS.get)
        del _WARMED_HOSTS[oldest]
        _WARM_COOKIES.pop(oldest, None)
    session = None
    try:
        session = _request_session(await _get_session(impersonate, proxy=proxy), impersonate, bool(proxy))
        resp = await get_public(session, f"{parsed.scheme}://{parsed.netloc}/", timeout=min(settings.max_timeout / 1000, 10, timeout))
        cookies = dict(resp.cookies.items()) if hasattr(resp, "cookies") else {}
        if cookies:
            logger.debug("session_warmed", host=parsed.netloc, cookies=len(cookies))
            _WARM_COOKIES[parsed.netloc] = dict(cookies)
        return cookies
    except Exception as exc:
        logger.debug("session_warm_failed", host=parsed.netloc, error=str(exc))
        return {}
    finally:
        if session is not None:
            await close_quietly(session)


async def _pick_proxy(pool, *, premium: bool = False):
    """A proxy from *pool*, or None when it holds none; an unhealthy one beats going direct."""
    if pool is None:
        return None
    entry = await pool.get_proxy(premium=True) if premium else None
    entry = entry or await pool.get_proxy()
    if entry is None and isinstance(pool, ProxyPool):
        entry = pool.last_resort()
        if entry is not None:
            logger.warning("proxy_pool_unhealthy_reusing", proxy=redact_url_creds(entry.url))
    return entry


def _report_proxy(entry, exc: Exception | None = None, *, browser: bool = False) -> None:
    """Record how a proxy did. Failures the target caused do not take the proxy out."""
    if entry is None:
        return
    if exc is None:
        entry.mark_success()
        return
    if browser:
        proxy_fault = is_proxy_error(exc) or isinstance(exc, TimeoutError)
    else:
        proxy_fault = not isinstance(exc, DNSError | SSLError | TooManyRedirects | UnsupportedContentError | SSRFError)
    if proxy_fault:
        entry.mark_failure(is_timeout=isinstance(exc, TimeoutError) or is_proxy_error(exc), backoff_seconds=settings.proxy_backoff_seconds)


@dataclass(slots=True, eq=False, repr=False)
class FetchResult:
    html: str
    status_code: int
    url: str
    _: KW_ONLY
    used_browser: bool = False
    challenge: ChallengeDetection | None = None
    resp_headers: dict[str, str] | None = None
    cookies: dict[str, str] | None = None
    screenshot_bytes: bytes | None = None
    pdf_bytes: bytes | None = None
    content_bytes: bytes | None = None
    action_warnings: list[str] | None = None
    network_requests: list[dict] | None = None
    console_logs: list[dict] | None = None
    mhtml_data: bytes | None = None
    ssl_info: dict | None = None
    retry_count: int = 0
    websocket_messages: list[dict] | None = None
    readability_html: str | None = None
    body_bytes: bytes | None = None
    measured: object | None = None
    network_responses: list[dict] | None = None
    incomplete: bool = False

    def __post_init__(self) -> None:
        self.resp_headers = self.resp_headers or {}
        self.cookies = self.cookies or {}
        self.action_warnings = self.action_warnings or []

    def header(self, name: str) -> str | None:
        """Value of a response header, whatever its case."""
        return next((value for key, value in self.resp_headers.items() if key.lower() == name), None)


_RENDERED_ONLY = (
    "actions",
    "capture_screenshot",
    "capture_pdf",
    "capture_network",
    "capture_console",
    "capture_mhtml",
    "capture_ssl",
    "capture_websocket",
    "geolocation",
    "scroll_to_bottom",
    "text_mode",
)


def needs_browser(options: dict) -> bool:
    """Whether fetch options ask for something only a rendered page has."""
    render = options.get("render")
    return any(options.get(name) for name in _RENDERED_ONLY) or bool(render and render.requested())


async def fetch_page(
    url: str,
    *,
    wait_for_js: bool | None = None,
    timeout: int = 30_000,
    browser_pool: object | None = None,
    proxy_pool: object | None = None,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    prefer_premium: bool = False,
    **browser_options,
) -> FetchResult:
    """Fetch a page over HTTP, escalating to another TLS target and then the browser when it is blocked.
    @param timeout int - milliseconds for the whole fetch, retries included
    @param prefer_premium bool - start with the residential proxies
    @param browser_options dict - options of _fetch_with_browser, ignored when the page is not rendered
    """
    timeout = min(timeout, settings.max_timeout)
    fetch_started = time.monotonic()

    def _left_ms() -> int:
        return timeout - int((time.monotonic() - fetch_started) * 1000)

    headers = _sanitize_headers(headers)
    proxy_entry = await _pick_proxy(proxy_pool, premium=prefer_premium)
    proxy_url: str | None = proxy_entry.url if proxy_entry is not None else None
    _browser_kwargs = dict(
        timeout=timeout,
        pool=browser_pool,
        headers=headers,
        cookies=cookies,
        proxy_url=proxy_url,
        **browser_options,
    )
    wants_images = bool(browser_options.get("capture_screenshot") or browser_options.get("capture_pdf"))

    async def _fetch_file(entry, page_cookies: dict[str, str] | None = None) -> FetchResult:
        """Download a file the browser opened, as the visitor the browser was."""
        profile = browser_pool.cookies_for(url) if isinstance(browser_pool, ProfilePool) else {}
        sent = {**profile, **(cookies or {}), **(page_cookies or {})}
        return await _fetch_with_curl(url, timeout=max(1_000, _left_ms()), headers=headers, cookies=sent or None, proxy=entry.url if entry is not None else None)

    def _without_images(result: FetchResult) -> FetchResult:
        """Drop pictures of the browser's file viewer, and say why the requested ones are missing."""
        result.screenshot_bytes = result.pdf_bytes = None
        if wants_images:
            result.action_warnings = [*result.action_warnings, FILE_IMAGES_WARNING]
        return result

    async def _browse(entry) -> FetchResult:
        try:
            result = await _fetch_with_browser(url, **_browser_kwargs)
        except Exception as exc:
            if "Download is starting" in str(exc):
                return _without_images(await _fetch_file(entry))
            _report_proxy(entry, exc, browser=True)
            raise
        _report_proxy(entry)
        mime = (result.header("content-type") or "").partition(";")[0].strip().lower()
        readable_image = mime in FORMATS["image"].mimes and not wants_images
        if result.status_code == 200 and (mime in FORMATS["pdf"].mimes or readable_image):
            result.body_bytes = None
            try:
                result.content_bytes = result.body_bytes = (await _fetch_file(entry, result.cookies)).content_bytes
            except Exception as exc:
                logger.warning("document_body_unavailable", url=url, error=str(exc) or type(exc).__name__)
            if result.content_bytes is None:
                result.incomplete = True
                result.action_warnings.append("The file was opened in the browser but could not be downloaded, so its text is missing")
            return _without_images(result)
        return result

    if browser_pool is not None and (wait_for_js or needs_browser(browser_options)):
        return await _browse(proxy_entry)
    headers = dict(headers or {})
    if not any(k.lower() == "referer" for k in headers):
        ref = random_referer()
        if ref:
            headers["Referer"] = ref
    retries = 0
    host = urlparse(url).netloc
    first_target = settings.impersonate or await _impersonate_for_host(host)
    cooldown = await _host_cooldown_remaining(host)
    if cooldown > 0:
        wait = min(cooldown, _COOLDOWN_APPLY_CAP_S, timeout / 3000)
        logger.info("host_cooldown_wait", url=url, seconds=round(wait, 1))
        await asyncio.sleep(wait)
    if settings.session_warming and not cookies and not any(is_credential_header(k) for k in headers):
        warm_cookies = await _warm_session(url, first_target, proxy_url, timeout / 4000)
        cookies = warm_cookies or cookies
    dns_retries = 2
    dropped = False
    for _dns_attempt in range(1, dns_retries + 3):
        try:
            result = await _fetch_with_curl(
                url,
                timeout=max(1_000, _left_ms()),
                impersonate=first_target,
                headers=headers,
                cookies=cookies,
                proxy=proxy_url,
            )
            _report_proxy(proxy_entry)
            break
        except DNSError as exc:
            if _dns_attempt > dns_retries:
                raise
            await asyncio.sleep(0.5 * _dns_attempt)
            logger.warning("dns_error_retry", url=url, attempt=_dns_attempt, error=str(exc))
        except Exception as exc:
            if not dropped and _is_dropped_connection(exc) and _left_ms() > 2_000:
                dropped = True
                retries += 1
                await asyncio.sleep(0.3)
                logger.info("dropped_connection_retry", url=url, error=str(exc))
                continue
            _report_proxy(proxy_entry, exc)
            raise
    challenge = _check_challenge(result)
    if challenge.detected:
        await _penalize_host(host, _parse_retry_after(result))
        logger.warning(
            "challenge_detected",
            url=url,
            type=challenge.challenge_type,
            impersonate=first_target,
            attempt=1,
        )
        prev_target = first_target

        merged_cookies = {**(cookies or {}), **result.cookies}
        curl_retries = settings.max_challenge_retries
        if browser_pool is not None and _is_browser_solvable(challenge):
            curl_retries = min(curl_retries, 1)
        for attempt in range(2, curl_retries + 2):
            retry_delay = _parse_retry_after(result)
            planned = retry_delay if retry_delay and retry_delay <= 30 else 2 ** (attempt - 1)
            if planned * 1000 + _MIN_RETRY_MS > _left_ms():
                break
            retries += 1
            if retry_delay and retry_delay <= 30:
                await asyncio.sleep(retry_delay)
            else:
                await _backoff(attempt)
            retry_target = fallback_impersonate(prev_target)
            retry_entry = await _pick_proxy(proxy_pool, premium=True)
            try:
                result = await _fetch_with_curl(
                    url,
                    timeout=max(1_000, _left_ms() - 500),
                    impersonate=retry_target,
                    headers=headers,
                    cookies=merged_cookies or None,
                    proxy=retry_entry.url if retry_entry is not None else None,
                )
                _report_proxy(retry_entry)
            except Exception as exc:
                _report_proxy(retry_entry, exc)
                logger.warning("challenge_retry_failed", url=url, impersonate=retry_target, error=str(exc))
                break
            merged_cookies.update(result.cookies)
            challenge = _check_challenge(result)
            if not challenge.detected:
                async with _host_targets_lock:
                    _host_targets[host] = retry_target
                logger.info(
                    "challenge_bypassed",
                    url=url,
                    impersonate=retry_target,
                    attempt=attempt,
                )
                break
            logger.warning(
                "challenge_detected",
                url=url,
                type=challenge.challenge_type,
                impersonate=retry_target,
                attempt=attempt,
            )
            prev_target = retry_target

        if challenge.detected and browser_pool is not None and _is_browser_solvable(challenge):
            logger.info("escalating_to_browser", url=url, type=challenge.challenge_type)
            browser_entry = await _pick_proxy(proxy_pool, premium=True)
            _browser_kwargs["proxy_url"] = browser_entry.url if browser_entry is not None else None

            _browser_kwargs["cookies"] = merged_cookies or _browser_kwargs.get("cookies")
            _browser_kwargs["timeout"] = max(3_000, _left_ms())
            return await _browse(browser_entry)
        if challenge.detected:
            result.challenge = challenge
            result.retry_count = retries
            return result

    while not challenge.detected and result.status_code in _RATE_LIMIT_STATUSES and retries < _RATE_LIMIT_MAX_RETRIES:
        delay = _parse_retry_after(result)
        if delay is None:
            delay = min(2 ** (retries + 1) + random.uniform(0, 1), 20.0)
        if delay * 1000 + _MIN_RETRY_MS > _left_ms():
            logger.info("rate_limited_no_budget", url=url, status=result.status_code, delay=round(delay, 1))
            break
        retries += 1
        logger.warning("rate_limited_retry", url=url, status=result.status_code, delay=round(delay, 1), attempt=retries)
        await asyncio.sleep(min(delay, _COOLDOWN_CAP_S))
        try:
            result = await _fetch_with_curl(
                url,
                timeout=max(1_000, _left_ms() - 500),
                impersonate=first_target,
                headers=headers,
                cookies=cookies,
                proxy=proxy_url,
            )
        except Exception as exc:
            _report_proxy(proxy_entry, exc)
            logger.warning("rate_limit_retry_failed", url=url, error=str(exc))
            break
        challenge = _check_challenge(result)
        if challenge.detected:
            await _penalize_host(host, _parse_retry_after(result))
            result.challenge = challenge
            break
    if result.status_code == 429 and not challenge.detected:
        await _penalize_host(host, _parse_retry_after(result))
    elif not challenge.detected:
        await _reward_host(host)
    if wait_for_js is None and browser_pool is not None and result.content_bytes is None:
        if needs_js_rendering(result.html, url=url):
            logger.info("js_rendering_detected", url=url)
            rendered = await _render_or_none(url, _browser_kwargs, _left_ms() - _RENDER_RESERVE_MS)
            if rendered is not None and _prefer_rendered(result, rendered):
                return rendered
    result.retry_count = retries
    return result


_MIN_RETRY_MS = 1_500
FILE_IMAGES_WARNING = "No screenshot or PDF was made: the URL is a file, not a web page"
_MIN_RENDER_MS = 3_000
_RENDER_RESERVE_MS = 1_000


def abandon(task: asyncio.Future) -> None:
    """Cancel a task without waiting for it, ignoring its outcome."""
    task.cancel()
    task.add_done_callback(lambda t: t.cancelled() or t.exception())


async def await_within(work: Awaitable, seconds: float, *, keep_fallback: bool):
    """Await work for a limited time, leaving it to unwind in the background afterwards.
    @param keep_fallback bool - return None on failure or timeout instead of raising
    """
    task = asyncio.ensure_future(work)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        abandon(task)
        if keep_fallback:
            return None
        raise TimeoutError("browser render exceeded the request timeout")
    if task.exception() is not None:
        if keep_fallback:
            return None
        raise task.exception()
    return task.result()


async def _render_or_none(url: str, browser_kwargs: dict, budget_ms: int) -> FetchResult | None:
    """Render within a time budget; None when it fails, since the caller already has a page."""
    if budget_ms < _MIN_RENDER_MS:
        return None
    try:
        return await await_within(_fetch_with_browser(url, **{**browser_kwargs, "timeout": budget_ms}), budget_ms / 1000, keep_fallback=False)
    except Exception as exc:
        logger.warning("js_render_failed", url=url, error=str(exc))
        return None


def _prefer_rendered(fetched: FetchResult, rendered: FetchResult) -> bool:
    """False when the browser was blocked or got an error where curl had a usable page."""
    if not 200 <= (fetched.status_code or 0) < 400:
        return True
    unusable = bool(rendered.challenge and rendered.challenge.detected) or (rendered.status_code or 0) >= 400 or not rendered.html
    return not unusable or len(visible_text(rendered.html)) > len(visible_text(fetched.html))


_DROPPED_CODES = frozenset({16, 18, 52, 55, 56, 92})


def _is_dropped_connection(exc: Exception) -> bool:
    return isinstance(exc, RequestException) and not isinstance(exc, SSLError | CurlTimeout) and int(getattr(exc, "code", 0) or 0) in _DROPPED_CODES


_META_REFRESH_RE = re.compile(r"""<meta\b[^>]*http-equiv=["']?refresh\b[^>]*>""", re.I)
_REFRESH_CONTENT_RE = re.compile(r"""content=["']?\s*(\d+(?:\.\d+)?)\s*[;,]\s*url\s*=\s*["']?([^"'>]+)""", re.I)
_NOSCRIPT_RE = re.compile(r"<noscript\b.*?</noscript>", re.I | re.S)


def _meta_refresh_target(html: str, url: str) -> str | None:
    """Target of an immediate meta refresh on a page with no content of its own."""
    if len(html) > 20_000 or "http-equiv" not in html.lower():
        return None
    tag = _META_REFRESH_RE.search(_NOSCRIPT_RE.sub("", html))
    m = _REFRESH_CONTENT_RE.search(tag.group(0)) if tag else None
    if not m or float(m.group(1)) > 5 or len(visible_text(html).split()) > 50:
        return None
    target = urljoin(url, html_lib.unescape(m.group(2).strip()))
    return target if target.startswith(("http://", "https://")) and target.split("#")[0] != url.split("#")[0] else None


class UnsupportedContentError(ValueError):
    result: FetchResult | None = None


def _is_binary(content_type: str, body: bytes) -> bool:
    mime = content_type.split(";")[0].strip().lower()
    if mime.startswith(("text/", "image/svg")) or mime.endswith(("html", "xml", "json")):
        return False
    return b"\0" in (body or b"")[:2048]


async def _fetch_with_curl(
    url: str,
    *,
    timeout: int = 30_000,
    impersonate: str = "safari184",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    proxy: str | None = None,
) -> FetchResult:
    """Fetch a page with a browser's TLS fingerprint, checking every redirect hop.
    @param timeout int - milliseconds
    """
    (metrics.fetch_tier_proxy if proxy else metrics.fetch_tier_curl).inc()
    timeout_s = timeout / 1000
    session = _request_session(await _get_session(impersonate, proxy=proxy), impersonate, bool(proxy))
    plain_cookies = _seed_cookies(session, url, cookies)
    started = time.monotonic()

    async def _single(target: str, verify: bool):
        same_site = target == url or shares_credentials(url, target)
        return await session.get(
            target,
            timeout=max(0.5, timeout_s - (time.monotonic() - started)),
            allow_redirects=False,
            headers=headers if same_site else without_credentials(headers),
            cookies=plain_cookies if same_site else None,
            verify=verify,
        )

    async def _guarded_get(target: str):
        try:
            return await _single(target, True)
        except SSLError as exc:
            if not settings.allow_insecure_ssl:
                logger.warning("curl_ssl_error", url=target, impersonate=impersonate, error=str(exc))
                raise
            logger.warning("curl_ssl_retry_no_verify", url=target, impersonate=impersonate, error=str(exc))
            return await _single(target, False)

    try:
        current = url
        resp = None
        html_text: str | None = None
        for hop in range(settings.max_redirects + 1):
            resp = await _guarded_get(current)
            if not proxy:
                assert_public_peer(getattr(resp, "primary_ip", None), current)
            content_type = resp.headers.get("content-type") or ""
            location = resp.headers.get("location")
            if resp.status_code in REDIRECT_STATUS and location:
                nxt = urljoin(current, location)
            else:
                if resp.status_code != 200 or is_served_document(content_type, str(resp.url), resp.content):
                    break
                if _is_binary(content_type, resp.content):
                    unsupported = UnsupportedContentError(f"Unsupported content type: {content_type or 'binary data'}")
                    unsupported.result = FetchResult("", resp.status_code, str(resp.url), resp_headers=dict(resp.headers.items()), body_bytes=resp.content)
                    raise unsupported
                html_text = _decode_body(resp, content_type)
                nxt = _meta_refresh_target(html_text, current)
                if not nxt:
                    break
                html_text = None
            if hop == settings.max_redirects:
                if settings.max_redirects:
                    raise TooManyRedirects(f"Exceeded {settings.max_redirects} redirects")
                break
            await assert_public_url(nxt)
            current = nxt
    except Exception as exc:
        logger.warning("curl_fetch_failed", url=url, impersonate=impersonate, error=str(exc))
        if isinstance(exc, CurlTimeout):
            raise TimeoutError(str(exc)) from exc
        raise
    finally:
        jar = _new_cookies(session, cookies)
        if proxy or isinstance(session, AsyncSession):
            await close_quietly(session)
    resp_headers = dict(resp.headers.items())
    resp_cookies = dict(jar)
    if hasattr(resp, "cookies"):
        resp_cookies.update(resp.cookies.items())
    is_document = resp.status_code < 400 and is_served_document(content_type, str(resp.url), resp.content)
    if html_text is None:
        html_text = "" if sniff_binary(resp.content) else _decode_body(resp, content_type)
    return FetchResult(
        html=html_text,
        status_code=resp.status_code,
        url=str(resp.url),
        resp_headers=resp_headers,
        cookies=resp_cookies,
        content_bytes=resp.content if is_document else None,
        body_bytes=resp.content,
    )


def _new_cookies(session, sent: dict[str, str] | None) -> dict[str, str]:
    """Cookies set along the redirect chain, without the ones the caller sent."""
    if not isinstance(session, AsyncSession):
        return {}
    try:
        return {c.name: c.value or "" for c in session.cookies.jar if (sent or {}).get(c.name) != c.value}
    except Exception:
        return {}


_CHARSET_RE = re.compile(rb'charset=["\']?\s*([\w\-]+)', re.IGNORECASE)


def _decode_body(resp, content_type: str) -> str:
    """Decode a body, detecting the charset when the declared one is missing or a mere default."""
    declared = (resp.encoding or "").lower() if "charset=" in content_type.lower() else ""

    if declared and declared not in ("iso-8859-1", "ascii", "us-ascii") and is_text_charset(declared):
        return resp.text
    body = resp.content
    if not body:
        return resp.text

    m = _CHARSET_RE.search(body[:4096])
    if m:
        enc = m.group(1).decode("ascii", "ignore")
        if is_text_charset(enc):
            return body.decode(enc, errors="replace")
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(body).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    return resp.text if is_text_charset(resp.encoding or "utf-8") else body.decode("utf-8", "replace")


def _capture_ws_frames(ws, messages: list[dict]) -> None:
    """Record a WebSocket's frames in *messages*."""
    url = ws.url

    def _recorder(direction: str):
        return lambda payload: messages.append({"direction": direction, "url": url, "data": str(payload)[:5000]})

    ws.on("framesent", _recorder("sent"))
    ws.on("framereceived", _recorder("received"))


def _close_popup(page) -> None:
    """Close a window the page opened."""
    task = asyncio.ensure_future(close_quietly(page))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


async def _settled_html(page) -> str:
    """The page's HTML, read again when the page moved on to another address meanwhile."""
    for _ in range(2):
        try:
            return await page.content()
        except Exception as exc:
            if "navigating" not in str(exc):
                raise
            await page.wait_for_load_state("domcontentloaded", timeout=_CF_SETTLE_MS)
    return await page.content()


_closing: set[asyncio.Future] = set()
_ACTIONS_RESERVE_MS = 1_000
_CF_WAIT_MS = 10_000
_CF_SETTLE_MS = 6_000
_CF_SOLVE_BUDGET_S = 20.0
_PROXY_ERROR_INDICATORS = frozenset(
    {
        "net::err_proxy",
        "net::err_tunnel",
        "connection refused",
        "connection reset",
        "connection timed out",
        "failed to connect",
        "could not resolve proxy",
    }
)


def is_proxy_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(indicator in msg for indicator in _PROXY_ERROR_INDICATORS)


@lru_cache(maxsize=1)
def _readability_js() -> str:
    path = Path(__file__).with_name("readability.js")
    return path.read_text(encoding="utf-8") if path.exists() else ""


_ARTICLE_HEADING_JS = """
const withHeading = (reader, html) => {
    try {
        const headings = [...document.querySelectorAll('h1')].filter((h) => h.getClientRects().length);
        const text = headings.length === 1 && headings[0].textContent.trim();
        if (!text) return html;
        const article = new DOMParser().parseFromString(html, 'text/html');
        const kept = [...article.querySelectorAll('h1, h2')].find((h) => h.textContent.trim() === text);
        if (!kept && !reader._headerDuplicatesTitle(headings[0])) return html;
        const heading = article.createElement('h1');
        heading.textContent = text;
        let place = article.body;
        while (place.children.length === 1 && place.firstElementChild.matches('div, section, article, main')) place = place.firstElementChild;
        if (kept) kept.replaceWith(heading); else place.prepend(heading);
        return article.body.innerHTML;
    } catch (e) {
        return html;
    }
};
"""


async def _run_readability_js(page) -> str | None:
    """Article HTML found by Mozilla Readability in the open page, with the page heading that it drops or demotes."""
    try:
        js = _readability_js()
        if not js:
            return None
        result = await page.evaluate(f"""
            () => {{
                {js}
                {_ARTICLE_HEADING_JS}
                try {{
                    const reader = new Readability(document.cloneNode(true));
                    const article = reader.parse();
                    return article ? withHeading(reader, article.content) : null;
                }} catch(e) {{
                    return null;
                }}
            }}
        """)
        if result and isinstance(result, str) and len(result) > 200:
            return result
    except Exception:
        pass
    return None


_MEASURE_TIMEOUT_S = 10.0


async def _show_scheme(page, scheme: str) -> None:
    """Render a page in its light or dark theme."""
    try:
        await page.emulate_media(color_scheme=scheme)
    except Exception as exc:
        logger.debug("color_scheme_failed", error=str(exc))


async def _measure(page, script: str | None):
    """Result of a script run in the page, or None when there is none or it fails."""
    if script is None:
        return None
    try:
        return await asyncio.wait_for(page.evaluate(script), timeout=_MEASURE_TIMEOUT_S)
    except Exception as exc:
        logger.warning("page_measure_failed", error=str(exc))
        return None


async def _fetch_with_browser(
    url: str,
    *,
    timeout: int = 30_000,
    pool: object,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    capture_screenshot: bool = False,
    screenshot_fullpage: bool = True,
    capture_pdf: bool = False,
    proxy_url: str | None = None,
    actions: list | None = None,
    geolocation: dict[str, float] | None = None,
    text_mode: bool = False,
    scroll_to_bottom: bool = False,
    capture_network: bool = False,
    capture_console: bool = False,
    capture_mhtml: bool = False,
    capture_ssl: bool = False,
    capture_websocket: bool = False,
    session_id: str | None = None,
    capture_body: bool = False,
    measure_script: str | None = None,
    render: RenderOptions | None = None,
) -> FetchResult:
    """Fetch a page with the browser.
    @param timeout int - milliseconds for loading and actions
    @param session_id str - keeps cookies and storage between fetches
    @param capture_body bool - also read the original body of the page
    @param measure_script str - our own script to run in the page's light theme, its result kept as ``measured``
    """
    _deadline = time.monotonic() + timeout / 1000
    (metrics.fetch_tier_proxy if proxy_url else metrics.fetch_tier_browser).inc()
    cookie_header = next((v for k, v in (headers or {}).items() if k.lower() == "cookie"), None)
    if cookie_header:
        pairs = (p.partition("=") for p in cookie_header.split(";"))
        cookies = {**{k.strip(): v.strip() for k, sep, v in pairs if sep and k.strip()}, **(cookies or {})}
    use_session = session_id and settings.browser_session_profiles and hasattr(pool, "acquire_session_page")

    render = render or RenderOptions()
    emulation = Emulation.from_options(render)
    use_isolated = bool(cookies or headers or geolocation or actions or emulation or render.block_popups) and not use_session and hasattr(pool, "new_isolated_page")
    if use_session:
        page = await pool.acquire_session_page(session_id, proxy_url=proxy_url)
    elif use_isolated:
        page = await pool.new_isolated_page(proxy_url=proxy_url, geolocation=geolocation, **({"emulation": emulation} if emulation else {}))
    else:
        page = await pool.acquire()

    async def _release(pg):
        if use_session:
            await pool.release_session_page(pg)
        elif use_isolated:
            await pool.release_isolated_page(pg)
        else:
            await pool.release(pg)

    network_requests: list[dict] = [] if capture_network else None
    console_logs: list[dict] = [] if capture_console else None

    _listeners: list[tuple[str, object]] = []

    def _listen(event: str, handler) -> None:
        page.on(event, handler)
        _listeners.append((event, handler))

    _routes: list[tuple[object, object]] = []
    key_guard = None
    credentials = None
    action_warnings: list[str] = []
    capture_warnings: list[str] = []
    image_warnings: list[str] = []
    proxied = bool(proxy_url) or getattr(pool, "filters_egress", False) is True
    recorder = ResponseRecorder(render.network_urls, proxied=proxied) if render.network_urls else None
    try:
        if proxy_url and not use_isolated and hasattr(pool, "replace_with_proxied_page") and not use_session:
            page = await pool.replace_with_proxied_page(page, proxy_url, geolocation=geolocation)
        if emulation and not use_isolated:
            await emulation.apply_to_page(page)
        if settings.browser_trace_enabled and hasattr(pool, "start_trace"):
            await pool.start_trace(page.context, name=session_id or "anon")
        if headers:
            plain = without_credentials(headers)
            secret = {k: v for k, v in headers.items() if is_credential_header(k) and k.lower() != "cookie"}
            if plain:
                await page.set_extra_http_headers(plain)
            if secret:
                try:
                    credentials = await _scope_credentials(page, url, secret)
                except Exception as exc:
                    logger.warning("browser_credentials_not_sent", url=url, error=str(exc))
                    action_warnings.append(f"Headers not sent, this browser cannot keep them to one site: {', '.join(secret)}")
        if cookies:
            cookie_list = [{"name": k, "value": v, "url": u} for u in _cookie_urls(url) for k, v in cookies.items()]
            await page.context.add_cookies(cookie_list)
        if text_mode:

            async def _media_block_handler(route, request=None):
                if route.request.resource_type in BLOCKED_MEDIA_TYPES:
                    return await route.abort()
                return await route.fallback()

            await page.route("**/*", _media_block_handler)
            _routes.append((page, _media_block_handler))
        if render.block_ads:
            await page.route("**/*", block_ad_request)
            _routes.append((page, block_ad_request))
        if key_guard := await KeyRequestGuard.attach(page, private=bool(use_session or use_isolated)):
            _routes.append((key_guard.target, key_guard.handle))
        if render.block_popups:
            _listen("popup", _close_popup)
        if recorder:
            _listen("response", recorder.on_response)
        if capture_network:

            def _on_request(req):
                if len(network_requests) >= _MAX_CAPTURE_ENTRIES:
                    return
                network_requests.append(
                    {
                        "url": req.url,
                        "method": req.method,
                        "resource_type": req.resource_type,
                        "headers": redact_headers(req.headers),
                    }
                )

            def _on_response(resp):
                if len(network_requests) >= _MAX_CAPTURE_ENTRIES:
                    return
                network_requests.append({"url": resp.url, "status": resp.status, "headers": redact_headers(resp.headers)})

            _listen("request", _on_request)
            _listen("response", _on_response)
        if capture_console:

            def _on_console(msg):
                if len(console_logs) >= _MAX_CAPTURE_ENTRIES:
                    return
                console_logs.append(
                    {
                        "type": msg.type,
                        "text": msg.text,
                        "location": str(msg.location) if hasattr(msg, "location") else None,
                    }
                )

            _listen("console", _on_console)
        websocket_messages: list[dict] = [] if capture_websocket else None
        if capture_websocket:
            _listen("websocket", lambda ws: _capture_ws_frames(ws, websocket_messages))
        if measure_script:
            await _show_scheme(page, "light")
        try:
            response = await goto_public(page, url, timeout=max(1, int((_deadline - time.monotonic()) * 1000)), wait_until="commit")
        except Exception as exc:
            if type(exc).__name__ == "TimeoutError":
                raise TimeoutError(str(exc)) from exc
            raise
        await assert_public_page(page, None if proxied else response)

        def _waitable_ms() -> int:
            return int((_deadline - time.monotonic()) * 1000) - reserve_ms(timeout)

        _popups_ms = min(2_000, timeout // 4) if render.block_popups else 0
        for _state, _cap in load_stages(render, timeout):
            _left = _waitable_ms() - _popups_ms
            if _left <= 250 and not render.wait_until:
                break
            if not await reached_state(page, _state, max(1, min(_cap, _left))) and render.wait_until:
                capture_warnings.append(f"wait_until: the page did not reach '{_state}' in time")
                break
        awaits_selector = render.wait_for_selector
        if awaits_selector and not _page_challenge(response.status if response else 200, {}, await _settled_html(page)).detected:
            if warning := await wait_for_visible(page, awaits_selector, _waitable_ms() - _popups_ms):
                capture_warnings.append(warning)
            awaits_selector = None
        wall_left = False
        keep = tuple(s for s in (render.wait_for_selector, render.screenshot_options and render.screenshot_options.selector) if s)
        if render.block_popups:
            wall_left = await dismiss_overlays(page, max(_waitable_ms() / 1000, 1.0), patience=4, keep=keep)
        if settings.humanize_interactions and not actions:
            await asyncio.sleep(random.uniform(0.05, 0.3))
        if actions:
            if key_guard:
                key_guard.before_actions(actions)
            left = int((_deadline - time.monotonic()) * 1000) - _ACTIONS_RESERVE_MS
            action_warnings += await run_actions(page, actions, max(left, _ACTIONS_RESERVE_MS))
        if scroll_to_bottom:
            try:
                if settings.humanize_interactions:
                    await human_scroll(page)
                else:
                    await page.evaluate(SCROLL_TO_BOTTOM_JS)
            except Exception as exc:
                logger.warning("scroll_to_bottom_failed", url=url, error=str(exc))
        measured = await _measure(page, measure_script)
        screenshot_bytes = None
        pdf_bytes = None

        async def _capture() -> None:
            """Clear overlays, then take the images before the page is rewritten for reading."""
            nonlocal screenshot_bytes, pdf_bytes, wall_left
            image_warnings.clear()
            if render.block_popups:
                wall_left = await dismiss_overlays(page, max(_waitable_ms() / 1000, 1.0), patience=2, strict=bool(actions), keep=keep)
            if render.block_ads:
                await remove_ad_slots(page)
            await assert_public_page(page)
            if capture_screenshot:
                screenshot_bytes, warning = await take_screenshot(page, render, full_page=screenshot_fullpage, deadline=_deadline)
                if warning:
                    image_warnings.append(warning)
            if capture_pdf:
                pdf_bytes, warning = await print_pdf(page, render.pdf_options)
                if warning:
                    image_warnings.append(warning)

        async def _read_page() -> str:
            if render.block_popups:
                await remove_dismissed(page)
            for script in (SHADOW_DOM_FLATTEN_JS, IFRAME_INLINE_JS):
                try:
                    await page.evaluate(script)
                except Exception:
                    pass
            return await _settled_html(page)

        if not render.block_popups:
            try:
                await page.evaluate(OVERLAY_REMOVAL_JS)
            except Exception:
                pass
        await _capture()
        html = await _read_page()
        status = response.status if response else 200
        resp_headers = dict(response.headers.items()) if response else {}
        challenge = _page_challenge(status, resp_headers, html)

        kind = challenge.challenge_type if challenge.detected else None
        if kind in _SOLVER_REQUIRED_CHALLENGES | _COOKIE_SOLVABLE_CHALLENGES and captcha_solver.get_solver().available:
            if kind in _SOLVER_REQUIRED_CHALLENGES:
                solved = await captcha_solver.solve_captcha_on_page(page, url, kind)
            else:
                solved = await captcha_solver.solve_cookie_challenge_on_page(page, url, kind, proxy=proxy_url)
            if solved:
                await reached_state(page, "networkidle", _CF_SETTLE_MS)
                html = await page.content()
                if not detect_challenge(status, {}, html).detected:
                    status = 200
                    challenge = ChallengeDetection(detected=False)
        if kind in _BROWSER_SOLVABLE_CHALLENGES:
            solved = False
            if settings.solve_cloudflare:
                logger.info("attempting_cf_solve", url=url)
                solved = await solve_cloudflare(page, max_seconds=_CF_SOLVE_BUDGET_S)
                if not solved and captcha_solver.get_solver().available:
                    logger.info("attempting_external_turnstile_solve", url=url)
                    solved = await captcha_solver.solve_captcha_on_page(page, url, "turnstile")
            if solved:
                html = await page.content()
                status = 200
                challenge = ChallengeDetection(detected=False)
            else:
                remaining = max(timeout - 5_000, 2_000)
                cf_wait = min(_CF_WAIT_MS, remaining)
                cf_settle = min(_CF_SETTLE_MS, remaining // 2)
                logger.info("waiting_for_cloudflare", url=url, cf_wait_ms=cf_wait)
                try:
                    before = page.url
                    await page.wait_for_url(lambda u: u != before, timeout=cf_wait)
                    await page.wait_for_load_state("networkidle", timeout=cf_settle)
                except Exception:
                    pass
                html = await page.content()
                challenge = _page_challenge(status, resp_headers, html)
                if not challenge.detected:
                    status = 200
        if kind or awaits_selector:
            if kind:
                await reached_state(page, "load", max(1, min(_CF_SETTLE_MS, _waitable_ms())))
            if awaits_selector and (warning := await wait_for_visible(page, awaits_selector, _waitable_ms())):
                capture_warnings.append(warning)
            measured = await _measure(page, measure_script)
            await _capture()
            html = await _read_page()
            if challenge.detected:
                challenge = _page_challenge(status, resp_headers, html)
                status = status if challenge.detected else 200
        await assert_public_page(page)
        mhtml_data = None
        ssl_info = None
        if capture_mhtml:
            cdp = None
            try:
                cdp = await page.context.new_cdp_session(page)
                snap = await cdp.send("Page.captureSnapshot", {"format": "mhtml"})
                mhtml_data = snap.get("data", "").encode("utf-8")
            except Exception as exc:
                logger.warning("mhtml_capture_failed", url=url, error=str(exc))
            finally:
                if cdp:
                    try:
                        await cdp.detach()
                    except Exception:
                        pass
            await assert_public_page(page)
        if capture_ssl and response:
            ssl_info = await _capture_ssl_info(response)
        if settings.browser_trace_enabled and hasattr(pool, "stop_trace"):
            await pool.stop_trace(page.context, name=session_id or "anon")

        readability_html = await _run_readability_js(page)
        incomplete = bool(capture_warnings) or (capture_screenshot and not screenshot_bytes) or (capture_pdf and not pdf_bytes)
        capture_warnings += image_warnings
        network_responses = await recorder.finish(max(0.5, min(5.0, _deadline - time.monotonic() - 0.5))) if recorder else None
        return FetchResult(
            html=html,
            status_code=status,
            url=page.url,
            used_browser=True,
            challenge=challenge if challenge.detected else None,
            resp_headers=resp_headers,
            screenshot_bytes=screenshot_bytes,
            pdf_bytes=pdf_bytes,
            action_warnings=[*action_warnings, *capture_warnings, *([WALL_WARNING] if wall_left else [])],
            incomplete=incomplete or any("error" in r for r in network_responses or ()),
            network_requests=network_requests,
            network_responses=network_responses,
            console_logs=console_logs,
            mhtml_data=mhtml_data,
            ssl_info=ssl_info,
            websocket_messages=websocket_messages,
            readability_html=readability_html,
            body_bytes=await _document_body(response, status) if capture_body else None,
            measured=measured,
            cookies=await _context_cookies(page, url, cookies) if use_session or use_isolated else None,
        )
    finally:
        if recorder:
            recorder.close()
        for event, handler in _listeners:
            try:
                page.remove_listener(event, handler)
            except Exception:
                pass
        for target, handler in _routes:
            try:
                await target.unroute("**/*", handler)
            except Exception:
                pass
        if credentials is not None:
            try:
                await credentials.detach()
            except Exception:
                pass
        if measure_script:
            await _show_scheme(page, "dark")
        await _release(page)


async def _document_body(response, status: int) -> bytes | None:
    """Body of the main document as it came over the wire, or None once a solved challenge replaced it."""
    if response is None or response.status != status:
        return None
    try:
        return await asyncio.wait_for(response.body(), _BODY_TIMEOUT_S)
    except Exception as exc:
        logger.warning("document_body_unavailable", url=response.url, error=str(exc))
        return None


_BODY_TIMEOUT_S = 10


def _cookie_urls(url: str) -> list[str]:
    """URLs to file the caller's cookies under, one per form of the host."""
    parsed = urlparse(url)
    hosts = _site_hosts(parsed.hostname or "")
    if len(hosts) == 1:
        return [url]
    port = f":{parsed.port}" if parsed.port else ""
    return [parsed._replace(netloc=f"{h}{port}").geturl() for h in hosts]


async def _scope_credentials(page, url: str, secret: dict[str, str]):
    """Send secret headers only to the site of *url*, checking every redirect hop (Chromium only).
    @return CDPSession - must be detached by the caller
    """
    names = {k.lower() for k in secret}
    values = {k.lower(): v for k, v in secret.items()}
    cdp = await page.context.new_cdp_session(page)

    async def _on_paused(event):
        request = event["request"]
        sent = request["headers"]
        if shares_credentials(url, request["url"]):
            headers = {**{k: v for k, v in sent.items() if k.lower() not in names}, **secret}
        else:
            headers = {k: v for k, v in sent.items() if values.get(k.lower()) != v}
        params: dict = {"requestId": event["requestId"]}
        if headers != sent:
            params["headers"] = [{"name": k, "value": v} for k, v in headers.items()]
        try:
            await cdp.send("Fetch.continueRequest", params)
        except Exception:
            pass

    cdp.on("Fetch.requestPaused", _on_paused)
    await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
    return cdp


async def _context_cookies(page, url: str, sent: dict[str, str] | None) -> dict[str, str]:
    """Cookies the site set in a private context, without the ones the caller sent."""
    try:
        jar = await page.context.cookies(url)
        return {c["name"]: c["value"] for c in jar if (sent or {}).get(c["name"]) != c["value"]}
    except Exception:
        return {}


async def _capture_ssl_info(response) -> dict | None:
    """Certificate details of the page's own connection; None over plain HTTP."""
    try:
        details = await response.security_details()
    except Exception as exc:
        logger.warning("ssl_capture_failed", error=str(exc))
        return None
    if not details:
        return None
    return {
        "subject": details.get("subjectName"),
        "issuer": details.get("issuer"),
        "protocol": details.get("protocol"),
        "valid_from": details.get("validFrom"),
        "valid_to": details.get("validTo"),
    }


_SILENT_BLOCK_MAX_BODY = 500
_BOT_CHECK_PATTERNS = [
    re.compile(r"making sure you.re not a bot", re.IGNORECASE),
    re.compile(r"difficulty:\s*\d+.*speed:\s*\d+kH/s", re.IGNORECASE | re.DOTALL),
    re.compile(r"anubis.*calculating\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"<title[^>]*>just a moment", re.IGNORECASE),
    re.compile(r"checking your browser before accessing", re.IGNORECASE),
    re.compile(r"enable javascript and cookies to continue", re.IGNORECASE),
    re.compile(r"powered and protected by\s*\n?\s*privacy", re.IGNORECASE),
    re.compile(r"this site is protected by.*bot detection", re.IGNORECASE),
    re.compile(r"<title[^>]*>access\s+denied", re.IGNORECASE),
    re.compile(r"<title[^>]*>(?:403 forbidden|forbidden)</title>", re.IGNORECASE),
]
_ERROR_PAGE_PATTERNS = [
    re.compile(r"<title[^>]*>\s*(?:502|503|504|500|400|403|404)\b", re.IGNORECASE),
    re.compile(r"\b(?:502|503|504)\s+(?:bad\s+gateway|service\s+unavailable|gateway\s+timeout)\b", re.IGNORECASE),
    re.compile(r"cloudfront.*(?:error|bad\s+gateway)", re.IGNORECASE | re.DOTALL),
    re.compile(r"request\s+could\s+not\s+be\s+satisfied", re.IGNORECASE),
    re.compile(r"please turn javascript on", re.IGNORECASE),
    re.compile(r"^(?:\s*(?:Loading\.\.\.|Try Again|Cancel)\s*)+$", re.MULTILINE),
    re.compile(r"<title[^>]*>loading\.\.\.</title>", re.IGNORECASE),
    re.compile(r"<title[^>]*>(?:domain for sale|this domain|buy this domain)", re.IGNORECASE),
    re.compile(r"this domain is for sale", re.IGNORECASE),
]
_REAL_PAGE_WORDS = 150
_EMBEDDED_WIDGETS = frozenset({"recaptcha", "hcaptcha", "meta_refresh"})


def _is_real_page(html: str) -> bool:
    """Whether a page has too much text to be an interstitial or error stub."""
    return len(visible_text(html).split()) >= _REAL_PAGE_WORDS


def _page_challenge(status: int, resp_headers: dict[str, str], html: str) -> ChallengeDetection:
    """``detect_challenge``, minus CAPTCHA widgets and meta refreshes on ordinary 2xx pages."""
    challenge = detect_challenge(status, resp_headers, html)
    if challenge.detected and challenge.challenge_type in _EMBEDDED_WIDGETS and 200 <= status < 300 and _is_real_page(html):
        return ChallengeDetection(detected=False)
    return challenge


def _check_challenge(result: FetchResult) -> ChallengeDetection:
    """Detect a challenge in a result, including silent blocks and block pages served with 200."""
    challenge = _page_challenge(result.status_code, result.resp_headers, result.html)
    if challenge.detected:
        return challenge
    if result.status_code in (403, 429) and len(result.html.strip()) < _SILENT_BLOCK_MAX_BODY:
        return ChallengeDetection(
            detected=True,
            challenge_type="silent_block",
            detail=f"Silent block detected (HTTP {result.status_code}, body {len(result.html)} chars)",
        )
    h = result.resp_headers
    if h.get("cf-mitigated") == "challenge":
        return ChallengeDetection(
            detected=True,
            challenge_type="cloudflare_mitigated",
            detail="cf-mitigated header indicates challenge",
        )

    if result.status_code == 200 and result.html:
        head = result.html[:4000]
        for kind, label, patterns in (("bot_check", "Bot check", _BOT_CHECK_PATTERNS), ("error_page", "Error page", _ERROR_PAGE_PATTERNS)):
            matched = next((p for p in patterns if p.search(head)), None)
            if matched and not _is_real_page(result.html):
                return ChallengeDetection(
                    detected=True,
                    challenge_type=kind,
                    detail=f"{label} detected in 200 response (pattern: {matched.pattern[:40]})",
                )
    return challenge


def _parse_retry_after(result: FetchResult) -> float | None:
    """Seconds to wait from the Retry-After header of a 429 or 503 response."""
    if result.status_code not in _RATE_LIMIT_STATUSES:
        return None
    retry_after = result.header("retry-after")
    if not retry_after:
        return None
    try:
        return float(retry_after)
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(retry_after).timestamp() - time.time())
    except Exception:
        return None
