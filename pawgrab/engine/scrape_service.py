from __future__ import annotations

import asyncio
import base64
import functools
import re
import time
from urllib.parse import urlparse

import orjson
import structlog

from pawgrab.config import settings
from pawgrab.engine import access, activity, plugins, profiles, scholarly, sessions
from pawgrab.engine import index as content_index
from pawgrab.engine.cache import get_cached, is_shareable, set_cached
from pawgrab.engine.cleaner import apply_selectors, extract_content, selector_warning
from pawgrab.engine.converter import (
    convert,
    fit_markdown,
    markdown_with_citations,
)
from pawgrab.engine.detector import needs_js_rendering
from pawgrab.engine.diff import compare_content, compare_screenshots, load_content, store_content
from pawgrab.engine.documents.service import ReadDocument, read_response
from pawgrab.engine.fetcher import FetchResult, UnsupportedContentError, abandon, await_within, fetch_page, needs_browser, reset_host_identity
from pawgrab.engine.iframes import inline_content_iframes
from pawgrab.engine.markdown_trim import trim_markdown
from pawgrab.engine.media import extract_all_media
from pawgrab.engine.metrics import metrics
from pawgrab.engine.page_outputs import add_page_outputs, add_raw
from pawgrab.engine.pagination import find_next_url
from pawgrab.engine.storage import save_later
from pawgrab.models.common import OutputFormat
from pawgrab.models.document import DocumentOptions
from pawgrab.models.page_outputs import ScrapeOutputOptions
from pawgrab.models.render import RenderOptions
from pawgrab.models.scrape import PageMetadata, ScrapeResponse
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import visible_text, word_count
from pawgrab.utils.tokens import estimate_tokens
from pawgrab.utils.url_safety import assert_allowed_target, shares_credentials, without_credentials

logger = structlog.get_logger()
_THIN_PAGE_WORDS = 150
_MIN_RENDER_BUDGET_MS = 3_000
_SCHOLARLY_RESERVE_MS = 4_000


def _remaining_ms(started: float, timeout: int) -> int:
    return timeout - int((time.monotonic() - started) * 1000)


_BLOCK_STATUSES = frozenset({401, 403, 406, 429, 503})
_BLOCKED_MAX_WORDS = 200
_AMBIGUOUS_CHALLENGES = frozenset({"recaptcha", "hcaptcha", "meta_refresh", "error_page"})
_SELECTOR_OPTIONS = ("css_selector", "excluded_selector", "excluded_tags")


def _is_blocked(result: FetchResult) -> bool:
    """Whether a fetch should be treated as refused by the site."""
    return bool(result.challenge and result.challenge.detected) or result.status_code in (403, 406, 429)


def _failure_reason(result: FetchResult, text: str) -> str | None:
    """Why a response is a block or server error rather than the page, or None.

    @param text str - extracted text; enough of it is never a failure, whatever the status
    """
    status = result.status_code or 0
    if len(text.split()) >= _BLOCKED_MAX_WORDS:
        return None
    challenge = result.challenge
    if challenge and challenge.detected and (challenge.challenge_type not in _AMBIGUOUS_CHALLENGES or status in _BLOCK_STATUSES):
        return f"Blocked by the site's bot protection ({challenge.challenge_type}, HTTP {status})"
    if status == 429:
        return "Rate limited by the site (HTTP 429)"
    if status >= 500:
        return f"The site returned a server error (HTTP {status})"
    if status >= 400 and not text.strip():
        return f"The site returned HTTP {status} with no content"
    return None


def _better_retry(result: FetchResult, retry: FetchResult) -> bool:
    """Whether an unblocked retry should replace the blocked response it was made for."""
    if _is_blocked(retry) or (retry.status_code or 0) >= 500:
        return False
    if retry.content_bytes is not None:
        return True
    words, blocked_words = (len(visible_text(r.html or "").split()) for r in (retry, result))
    return words > 0 and (blocked_words < _BLOCKED_MAX_WORDS or words >= blocked_words)


def _head_html(html: str) -> str:
    """The document's own <head> with an empty body."""
    head = re.search(r"<head\b.*?</head>", html, re.I | re.S)
    lang = re.search(r"<html\b[^>]*>", html, re.I)
    return f"{lang.group(0) if lang else '<html>'}{head.group(0) if head else ''}<body></body></html>"


_SPA_SHELL_PATTERNS = (
    "this html file is a template",
    "if you open it directly in the browser, you will see an empty page",
    "google tag manager (noscript)",
)


async def _fire_hooks(event: str, hooks: object | None, **kwargs) -> bool:
    """Run the loaded plugins, then the hooks of this call; False if a plugin failed."""
    plugins_ok = await plugins.plugin_manager.fire(event, **kwargs)
    if hooks:
        await hooks.fire(event, **kwargs)
    return plugins_ok


def _measured(scrape):
    """Decorate a scrape to record its metrics and report its errors to hooks."""

    @functools.wraps(scrape)
    async def wrapper(url: str, **kwargs):
        metrics.scrape_total.inc()
        started = time.monotonic()
        succeeded = False
        try:
            response = await scrape(url, **kwargs)
            succeeded = response.success
            if response.cache_hit:
                metrics.scrape_cached.inc()
                activity.note_cache_hit()
            return response
        except Exception as exc:
            await _fire_hooks("on_error", kwargs.get("hooks"), url=url, error=exc)
            raise
        finally:
            (metrics.scrape_success if succeeded else metrics.scrape_failed).inc()
            metrics.scrape_duration.observe(time.monotonic() - started)

    return wrapper


@_measured
async def scrape_url(
    url: str,
    *,
    formats: list[OutputFormat] | None = None,
    wait_for_js: bool | None = None,
    timeout: int = 30_000,
    include_metadata: bool = True,
    browser_pool: object | None = None,
    proxy_pool: object | None = None,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    screenshot: bool = False,
    screenshot_fullpage: bool = True,
    pdf: bool = False,
    monitor: bool = False,
    monitor_ttl: int | None = None,
    citations: bool = False,
    fit_markdown_query: str | None = None,
    fit_markdown_top_k: int = 5,
    follow_next: int = 0,
    actions: list | None = None,
    excluded_tags: list[str] | None = None,
    excluded_selector: str | None = None,
    css_selector: str | None = None,
    word_count_threshold: int | None = None,
    content_filter: str | None = None,
    content_filter_query: str | None = None,
    only_main_content: bool = True,
    browser_type: str | None = None,
    geolocation: dict[str, float] | None = None,
    text_mode: bool = False,
    scroll_to_bottom: bool = False,
    capture_network: bool = False,
    capture_console: bool = False,
    capture_mhtml: bool = False,
    extract_media: bool = False,
    capture_ssl: bool = False,
    capture_websocket: bool = False,
    llm_ready: bool = False,
    cache_ttl: int | None = None,
    session_id: str | None = None,
    profile: str | None = None,
    hooks: object | None = None,
    anonymous_cookies: bool = False,
    save: bool = True,
    outputs: ScrapeOutputOptions | None = None,
    document: DocumentOptions | dict | None = None,
    render: RenderOptions | None = None,
) -> ScrapeResponse:
    """Run the scrape pipeline: robots, rate limit, fetch, clean, convert.

    @param anonymous_cookies bool - cookies came from the site, not the caller, so the page may be shared
    @param save bool - write the result to the storage backend
    @param outputs ScrapeOutputOptions - links, images, contacts, raw bodies and other extra page outputs
    @param document DocumentOptions - how to read a URL that returns a file
    @param profile str - saved browser profile to use
    """
    personal_cookies = None if anonymous_cookies else cookies
    if formats is None:
        formats = [OutputFormat.MARKDOWN]
    started = time.monotonic()
    document_options = DocumentOptions.model_validate(document or {})
    async with asyncio.timeout(timeout / 1000):
        await guard_url(url)
    if profile:
        browser_pool, wait_for_js, cookies = await profiles.apply(profile, url, browser_pool=browser_pool, wait_for_js=wait_for_js, cookies=cookies)

    effective_cache_ttl = cache_ttl if cache_ttl is not None else settings.cache_ttl
    cache_params = {
        "formats": [getattr(f, "value", f) for f in formats],
        "wait_for_js": wait_for_js,
        "include_metadata": include_metadata,
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "screenshot": screenshot and ("full" if screenshot_fullpage else "viewport"),
        "pdf": pdf,
        "citations": citations,
        "fit_markdown": fit_markdown_query and [fit_markdown_query, fit_markdown_top_k],
        "follow_next": follow_next,
        "excluded_tags": excluded_tags,
        "excluded_selector": excluded_selector,
        "css_selector": css_selector,
        "word_count_threshold": word_count_threshold,
        "content_filter": content_filter,
        "content_filter_query": content_filter_query,
        "only_main_content": only_main_content,
        "browser_type": browser_type,
        "geolocation": geolocation,
        "text_mode": text_mode,
        "scroll_to_bottom": scroll_to_bottom,
        "capture_network": capture_network,
        "capture_console": capture_console,
        "capture_mhtml": capture_mhtml,
        "extract_media": extract_media,
        "capture_ssl": capture_ssl,
        "capture_websocket": capture_websocket,
        "llm_ready": llm_ready,
        "document": document_options.model_dump(mode="json"),
        "render": render.requested() if render else None,
        "plugins": plugins.plugin_manager.names or None,
        "outputs": outputs and outputs.model_dump(mode="json", exclude_unset=True),
        "domain_limits": access.domain_limits(),
    }
    use_cache = (
        effective_cache_ttl > 0
        and plugins.plugin_manager.cacheable
        and is_shareable(url=url, headers=headers, cookies=cookies, session_id=session_id or profile, actions=actions, monitor=monitor, hooks=hooks)
    )
    if use_cache:
        cached = await get_cached(url, cache_params)
        if cached:
            try:
                resp = ScrapeResponse(**cached)
            except ValueError:
                logger.warning("cache_entry_invalid", url=url)
            else:
                assert_allowed_target(resp.url)
                resp.cache_hit = True
                return resp

    shareable = is_shareable(url=url, headers=headers, cookies=personal_cookies, session_id=session_id or profile, actions=actions)
    request_warnings: list[str] = []
    if session_id:
        session_data = await sessions.get_session(session_id)
        if session_data is None:
            request_warnings.append(f"Session '{session_id}' was not found or has expired; no saved cookies or headers were sent")
            session_id = None
        else:
            if session_cookies := sessions.cookies_for_url(session_data, url):
                cookies = {**session_cookies, **(cookies or {})}
            if session_headers := session_data.get("headers"):
                headers = {**session_headers, **(headers or {})}
    plugins_ok = await _fire_hooks("before_fetch", hooks, url=url)
    pool_engine = getattr(browser_pool, "_browser_type", None)
    if browser_type and isinstance(pool_engine, str) and browser_type != pool_engine:
        request_warnings.append(f"browser_type '{browser_type}' ignored: this server runs {pool_engine}")
    doi_fallback = settings.scholarly_fallback and bool(scholarly.doi_candidates(url))
    reserve = _SCHOLARLY_RESERVE_MS if doi_fallback else 0
    fetch_kwargs = {
        "timeout": max(1_000, _remaining_ms(started, timeout) - reserve),
        "browser_pool": browser_pool,
        "proxy_pool": proxy_pool,
        "headers": headers,
        "cookies": cookies,
        "capture_screenshot": screenshot,
        "screenshot_fullpage": screenshot_fullpage,
        "capture_pdf": pdf,
        "actions": actions,
        "geolocation": geolocation,
        "text_mode": text_mode,
        "scroll_to_bottom": scroll_to_bottom,
        "capture_network": capture_network,
        "capture_console": capture_console,
        "capture_mhtml": capture_mhtml,
        "capture_ssl": capture_ssl,
        "capture_websocket": capture_websocket,
        "capture_body": bool(outputs and outputs.raw_base64),
        "session_id": session_id,
        "render": render,
    }
    if wait_for_js is None and needs_browser(fetch_kwargs):
        wait_for_js = True
    fetch_kwargs["wait_for_js"] = wait_for_js
    page_task = asyncio.ensure_future(fetch_page(url, **fetch_kwargs))
    timed_out = False
    try:
        done, _ = await asyncio.wait({page_task}, timeout=max(1.0, (_remaining_ms(started, timeout) - reserve) / 1000))
    except asyncio.CancelledError:
        page_task.cancel()
        raise
    if done:
        try:
            result = page_task.result()
        except TimeoutError:
            if not doi_fallback:
                raise
            timed_out = True
            result = FetchResult("", 504, url)
        except UnsupportedContentError as exc:
            if not (outputs and outputs.raw_base64 and exc.result):
                raise
            response = _binary_response(exc.result, outputs, include_metadata=include_metadata)
            response.warnings += request_warnings
            return response
    else:
        timed_out = True
        abandon(page_task)
        logger.warning("fetch_deadline_exceeded", url=url, timeout_ms=timeout)
        result = FetchResult("", 504, url)

    if not timed_out and not result.used_browser and result.content_bytes is None and browser_pool is not None and wait_for_js is None:
        _visible = visible_text(result.html or "")
        if len(_visible.split()) < _THIN_PAGE_WORDS or needs_js_rendering(result.html or "", url=url):
            handoff_cookies = {**(cookies or {}), **(result.cookies or {})}
            curl_ok = 200 <= (result.status_code or 0) < 400 and bool(_visible)
            answered = curl_ok or (result.status_code or 0) >= 400
            budget = _remaining_ms(started, timeout) - reserve
            browser_result = None
            if budget >= _MIN_RENDER_BUDGET_MS:
                rendering = fetch_page(url, **{**fetch_kwargs, "wait_for_js": True, "timeout": budget, "cookies": handoff_cookies or None})
                browser_result = await await_within(rendering, budget / 1000 + 1, keep_fallback=answered)
            if browser_result and browser_result.html and not (curl_ok and _is_blocked(browser_result)):
                if len(visible_text(browser_result.html)) > len(_visible):
                    result = browser_result

    blocked = _is_blocked(result)
    retry_floor = _MIN_RENDER_BUDGET_MS + reserve
    if settings.fetch_escalation_retry and blocked and not result.used_browser and _remaining_ms(started, timeout) >= retry_floor:
        logger.warning("fetch_blocked_escalating", url=url, status=result.status_code)
        await reset_host_identity(url)
        budget = _remaining_ms(started, timeout) - reserve
        retry = fetch_page(url, **{**fetch_kwargs, "wait_for_js": True, "prefer_premium": True, "timeout": budget})
        esc_result = await await_within(retry, budget / 1000, keep_fallback=True)
        if esc_result is not None and _better_retry(result, esc_result):
            result = esc_result
    scholarly_source: str | None = None
    page_unusable = (result.challenge and result.challenge.detected) or (result.status_code or 0) >= 400 or not (result.html or result.content_bytes)
    if doi_fallback and page_unusable:
        record = await scholarly.fetch_record(url, timeout_s=max(2.0, min(6.0, _remaining_ms(started, timeout) / 1000)))
        if record and access.allows(record.url):
            logger.info("scholarly_fallback_used", url=url, status=result.status_code, source=record.source)
            scholarly_source = f"{record.source} (page returned HTTP {result.status_code})"
            result = FetchResult(record.html, 200, record.url)
            timed_out = False
    if timed_out:
        raise TimeoutError(f"Request timed out after {timeout}ms")
    assert_allowed_target(result.url or url)
    fetched_html = result.html
    plugins_ok &= await _fire_hooks("after_fetch", hooks, url=url, result=result)
    if result.html != fetched_html:
        result.readability_html = None
    raw_html = result.html
    read_document: ReadDocument | None = None
    if result.content_bytes is not None:
        read_document = await read_response(result, document_options, seconds=_remaining_ms(started, timeout) / 1000)
        use_cache = use_cache and not read_document.incomplete
    indexable = shareable
    if result.content_bytes is None and result.html and 200 <= (result.status_code or 0) < 400:

        async def _frame(frame_url: str, frame_timeout: int) -> str | None:
            await guard_url(frame_url)
            own_site = shares_credentials(url, frame_url)
            r = await fetch_page(
                frame_url,
                wait_for_js=False,
                timeout=frame_timeout,
                proxy_pool=proxy_pool,
                headers=headers if own_site else without_credentials(headers),
                cookies=cookies if own_site else None,
            )
            if not 200 <= (r.status_code or 0) < 400 or _is_blocked(r):
                return None
            frame_urls.append(r.url or frame_url)
            return r.html

        frame_urls: list[str] = []

        with_frames = await inline_content_iframes(result.html, result.url or url, _frame, _remaining_ms(started, timeout))
        if with_frames != result.html:
            result.html = with_frames
            result.readability_html = None
            indexable = indexable and all(_same_host(result.url or url, frame_url) for frame_url in frame_urls)
    plugins_ok &= await _fire_hooks("before_extract", hooks, url=url, html=result.html)
    content_kwargs = {
        "excluded_tags": excluded_tags,
        "excluded_selector": excluded_selector,
        "css_selector": css_selector,
        "word_count_threshold": word_count_threshold,
        "content_filter": content_filter,
        "content_filter_query": content_filter_query,
    }
    keep = {"links": outputs.include_links, "images": outputs.include_images} if outputs else None
    response = await asyncio.to_thread(
        build_response,
        result,
        formats=formats,
        include_metadata=include_metadata,
        citations=citations,
        fit_markdown_query=fit_markdown_query,
        fit_markdown_top_k=fit_markdown_top_k,
        only_main_content=only_main_content,
        keep=keep,
        document=read_document,
        **content_kwargs,
    )
    response.warnings.extend(request_warnings)

    if follow_next and response.markdown:
        indexable &= await _stitch_next_pages(
            response,
            requested_url=url,
            first_html=result.html,
            first_url=result.url,
            limit=follow_next,
            fetch_kwargs={**fetch_kwargs, "timeout": min(timeout, settings.max_timeout)},
            content_kwargs=content_kwargs,
            keep=keep,
        )
    if llm_ready and response.markdown:
        response.markdown = _clean_for_llm(response.markdown)
    if extract_media:
        response.media = extract_all_media(result.html, result.url)
    if outputs:
        filters = {name: content_kwargs[name] for name in _SELECTOR_OPTIONS}
        await add_page_outputs(response, result, raw_html, outputs, filters=filters, budget_s=_remaining_ms(started, timeout) / 1000)
    if result.network_requests:
        response.network_requests = result.network_requests
    if result.network_responses is not None:
        response.network_responses = result.network_responses
    if result.console_logs:
        response.console_logs = result.console_logs
    if result.mhtml_data:
        response.mhtml_base64 = base64.b64encode(result.mhtml_data).decode()
    if result.ssl_info:
        response.ssl_certificate = result.ssl_info
    if result.websocket_messages:
        response.websocket_messages = result.websocket_messages
    if include_metadata and response.metadata:
        response.metadata.retry_count = result.retry_count
    if scholarly_source:
        if response.metadata:
            response.metadata.content_source = scholarly_source.split(" ")[0]
        response.warnings.append(f"The page was blocked; content is the open publication record from {scholarly_source}.")
    if result.action_warnings:
        response.warnings.extend(result.action_warnings)
    if result.screenshot_bytes:
        response.screenshot_base64 = base64.b64encode(result.screenshot_bytes).decode()
    if result.pdf_bytes:
        response.pdf_base64 = base64.b64encode(result.pdf_bytes).decode()
    plugins_ok &= await _fire_hooks("after_extract", hooks, url=url, response=response)
    if monitor:
        text_content = response.markdown or response.text or ""
        snapshot = access.private_name(f"{url} profile={profile}" if profile else url)
        await load_content(snapshot)
        response.diff = compare_content(snapshot, text_content)
        await store_content(snapshot, text_content, ttl=monitor_ttl)
        if result.screenshot_bytes:
            response.screenshot_diff = await compare_screenshots(_screenshot_key(snapshot, render, full_page=screenshot_fullpage), result.screenshot_bytes, ttl=monitor_ttl)

    if session_id and result.cookies:
        try:
            await sessions.merge_cookies_for_session(session_id, result.cookies, url=result.url or url)
        except Exception:
            pass

    status = result.status_code or (response.metadata.status_code if response.metadata else 200)
    if save and shareable and response.success:
        save_later("scrape", url, response.model_dump())
    if use_cache and plugins_ok and not result.incomplete and response.success and status < 400:
        await set_cached(url, cache_params, response.model_dump(), ttl=effective_cache_ttl)

    if response.success and status < 400 and response.markdown and indexable and plugins_ok:
        try:
            title = response.metadata.title if response.metadata else ""
            description = response.metadata.description if response.metadata else ""
            await content_index.upsert(url, response.markdown, title or "", description or "", final_url=response.url)
        except Exception:
            pass
    return response


def _binary_response(result: FetchResult, outputs: ScrapeOutputOptions, *, include_metadata: bool) -> ScrapeResponse:
    """Response for a file that has no text to extract, carrying only its bytes."""
    response = ScrapeResponse(success=True, url=result.url)
    if include_metadata:
        response.metadata = PageMetadata(url=result.url, status_code=result.status_code)
    response.warnings = ["The response is a binary file; only raw_base64 is returned", *add_raw(response, result, "", outputs.model_copy(update={"raw_html": False}))]
    return response


def _screenshot_key(url: str, render: RenderOptions | None, *, full_page: bool = True) -> str:
    """What to file a monitored screenshot under, so captures made with different options are never compared."""
    asked = (render.requested() if render else {}) | ({} if full_page else {"full_page": False})
    return f"{url}#{orjson.dumps(asked, option=orjson.OPT_SORT_KEYS).decode()}" if asked else url


async def _stitch_next_pages(
    response: ScrapeResponse,
    *,
    requested_url: str,
    first_html: str,
    first_url: str,
    limit: int,
    fetch_kwargs: dict,
    content_kwargs: dict | None = None,
    keep: dict[str, bool] | None = None,
) -> bool:
    """Follow rel="next" links and append each page's markdown to the response.
    @param requested_url str - the URL the caller's headers and cookies are for
    @return bool - whether all the text came from the first page's host
    """
    limit = max(0, min(limit, 20))
    seen = {first_url}
    origin = urlparse(first_url).netloc
    html = first_html
    current = first_url
    pages_followed = 0
    one_host = True

    css_scoped = any((content_kwargs or {}).get(k) for k in _SELECTOR_OPTIONS)
    next_fetch_kwargs = {k: v for k, v in fetch_kwargs.items() if k != "actions" and not k.startswith("capture_")}
    for _ in range(limit):
        nxt = find_next_url(html, current)
        if not nxt or nxt in seen:
            break

        if urlparse(nxt).netloc != origin:
            break
        seen.add(nxt)
        try:
            async with asyncio.timeout(fetch_kwargs["timeout"] / 1000):
                await guard_url(nxt)
                if not shares_credentials(requested_url, nxt):
                    next_fetch_kwargs |= {"headers": without_credentials(fetch_kwargs["headers"]), "cookies": None}
                nresult = await fetch_page(nxt, **next_fetch_kwargs)
        except Exception as exc:
            response.warnings.append(f"Stopped following rel=next at {nxt}: {type(exc).__name__}")
            break
        if _is_blocked(nresult) or (nresult.status_code or 0) >= 400:
            response.warnings.append(f"Stopped following rel=next at {nxt}: HTTP {nresult.status_code}")
            break
        page_html = nresult.html if css_scoped else nresult.readability_html or nresult.html
        page_cleaned = await asyncio.to_thread(extract_content, page_html, url=nresult.url, **(content_kwargs or {}))
        page_md = await asyncio.to_thread(convert, page_cleaned.content_html, OutputFormat.MARKDOWN, base_url=nresult.url)
        page_md = trim_markdown(page_md, **(keep or {}))
        if page_md.strip():
            response.markdown = (response.markdown or "") + "\n\n" + page_md
            one_host = one_host and _same_host(first_url, nresult.url)
        html = nresult.html
        current = nresult.url
        pages_followed += 1
    if pages_followed:
        response.warnings.append(f"Stitched {pages_followed} additional page(s) via rel=next")
    return one_host


def _same_host(a: str, b: str) -> bool:
    return urlparse(a).hostname == urlparse(b).hostname


def _lost_most(content_html: str, article_html: str) -> bool:
    """Whether less than half of an article's text is left after extraction."""
    return 2 * len(visible_text(content_html)) < len(visible_text(article_html))


def build_response(
    result: FetchResult,
    *,
    formats: list[OutputFormat],
    include_metadata: bool,
    citations: bool = False,
    fit_markdown_query: str | None = None,
    fit_markdown_top_k: int = 5,
    excluded_tags: list[str] | None = None,
    excluded_selector: str | None = None,
    css_selector: str | None = None,
    word_count_threshold: int | None = None,
    content_filter: str | None = None,
    content_filter_query: str | None = None,
    only_main_content: bool = True,
    keep: dict[str, bool] | None = None,
    document: ReadDocument | None = None,
) -> ScrapeResponse:
    scoped = bool(css_selector or excluded_selector or excluded_tags)
    whole_document = document is not None and not (scoped or word_count_threshold or content_filter)
    use_article = bool(result.readability_html) and only_main_content and not scoped
    extraction_html = result.readability_html if use_article else result.html
    extract = functools.partial(
        extract_content,
        url=result.url,
        excluded_tags=excluded_tags,
        excluded_selector=excluded_selector,
        css_selector=css_selector,
        word_count_threshold=word_count_threshold,
        content_filter=content_filter,
        content_filter_query=content_filter_query,
    )
    cleaned = extract(_head_html(extraction_html) if whole_document else extraction_html)
    if use_article and not (word_count_threshold or content_filter) and _lost_most(cleaned.content_html, extraction_html):
        use_article = False
        cleaned = extract(result.html)
    if (use_article or css_selector) and include_metadata:
        page = extract_content(_head_html(result.html), url=result.url)
        for field in ("title", "description", "language", "author", "publish_date"):
            if getattr(page, field):
                setattr(cleaned, field, getattr(page, field))
    warnings = []
    if content_filter == "bm25" and not content_filter_query:
        warnings.append("content_filter 'bm25' was not applied: it needs content_filter_query")
    if warning := selector_warning(css_selector, cleaned.selector_match):
        warnings.append(warning)
    if result.challenge and result.challenge.detected:
        warnings.append(result.challenge.detail)
    if (result.status_code or 0) >= 400:
        warnings.append(f"The page returned HTTP {result.status_code}")
    response = ScrapeResponse(success=True, url=result.url, warnings=warnings)
    if document is not None:
        response.document = document.info
        response.warnings += document.warnings
    if only_main_content and not whole_document:
        body_html = cleaned.content_html
    elif scoped:
        body_html, _ = apply_selectors(extraction_html, excluded_tags, excluded_selector, css_selector)
    else:
        body_html = extraction_html
    verbatim = document.verbatim if whole_document else {}
    text_content = ""
    for fmt in formats:
        converted = verbatim.get(fmt.value) or convert(body_html, fmt, base_url=result.url)
        match fmt:
            case OutputFormat.MARKDOWN:
                md = trim_markdown(converted, **(keep or {}))
                if fit_markdown_query:
                    md = fit_markdown(md, fit_markdown_query, top_k=fit_markdown_top_k)
                if citations:
                    md = markdown_with_citations(md)
                response.markdown = md
                text_content = md
            case OutputFormat.HTML:
                response.html = converted
            case OutputFormat.TEXT:
                response.text = converted
                text_content = converted
            case OutputFormat.JSON:
                response.json_data = orjson.loads(converted)
            case OutputFormat.CSV:
                response.csv_data = converted
            case OutputFormat.XML:
                response.xml_data = converted
    if not text_content:
        text_content = convert(body_html, OutputFormat.TEXT)

    stripped_text = text_content.strip()
    failure = _failure_reason(result, stripped_text)
    if failure:
        response.success = False
        response.error = failure
        if result.challenge and result.challenge.detected:
            response.markdown = response.html = response.text = response.json_data = response.csv_data = response.xml_data = None
            text_content = ""
    if document is not None and document.error and not failure:
        response.success = False
        response.error = str(document.error)
    if not failure and not result.used_browser and document is None:
        text_lower = stripped_text.lower()
        if (len(stripped_text) < 200 and needs_js_rendering(result.html, url=result.url)) or any(p in text_lower for p in _SPA_SHELL_PATTERNS):
            response.success = False
            response.error = "Page requires JavaScript rendering; re-scrape with wait_for_js=true"
            return response
    if include_metadata:
        response.metadata = PageMetadata(
            title=cleaned.title,
            description=cleaned.description,
            language=cleaned.language,
            author=cleaned.author or None,
            publish_date=cleaned.publish_date or None,
            url=result.url,
            status_code=result.status_code,
            word_count=word_count(text_content),
            token_count_estimate=estimate_tokens(text_content),
        )
    return response


_FENCED_CODE_RE = re.compile(r"(^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\2[ \t]*$)", re.M | re.S)
_LINK_TARGET = r"(?:<[^>\n]*>|(?:[^()\s]|\([^()\s]*\))+)(?:\s+\"[^\"\n]*\")?"


def _clean_for_llm(markdown: str) -> str:
    """Strip in-page links, image URLs, HTML comments and blank lines outside code blocks."""
    parts = _FENCED_CODE_RE.split(markdown)
    return "".join(part if i % 3 == 1 else _clean_prose(part) for i, part in enumerate(parts) if i % 3 != 2).strip()


def _clean_prose(text: str) -> str:
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"^[ \t]*\[[^\]\n]*\]\(#[^)\n]*\)[ \t]*$", "", text, flags=re.M)
    text = re.sub(rf"!\[([^\]\n]*)\]\({_LINK_TARGET}\)", r"\1", text)
    text = re.sub(r"\[([^\]\n]*)\]\(\s*\)", r"\1", text)
    return re.sub(r"\n{3,}", "\n\n", text)
