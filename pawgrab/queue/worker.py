from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import random
import re
import time
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse

import orjson
import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from arq.worker import Retry
from bs4 import BeautifulSoup
from redis.exceptions import RedisError

from pawgrab.ai.extractor import extract_from_url
from pawgrab.config import settings
from pawgrab.engine.crawl_strategy import get_strategy
from pawgrab.engine.dispatcher import MemoryAdaptiveDispatcher
from pawgrab.engine.extractors import get_extractor
from pawgrab.engine.fetcher import UnsupportedContentError, close_sessions, fetch_page
from pawgrab.engine.metrics import metrics
from pawgrab.engine.robots import crawl_hints
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.storage import drain, save_later
from pawgrab.engine.url_filter import (
    ContentTypeFilter,
    DomainFilter,
    DuplicateFilter,
    FilterChain,
    PathFilter,
)
from pawgrab.engine.webhook import send_webhook
from pawgrab.models.common import OutputFormat
from pawgrab.models.crawl import CrawlStatus
from pawgrab.models.extract import ExtractResponse
from pawgrab.queue.manager import (
    DEAD_ERROR,
    HEARTBEAT_S,
    MAX_TRIES,
    append_result,
    beat,
    begin_run,
    clear_results,
    collect_dead_jobs,
    delete_checkpoint,
    end_run,
    get_job,
    get_webhook_url,
    is_cancel_requested,
    load_checkpoint,
    publish_event,
    record_dead_letter,
    save_checkpoint,
    update_job,
)
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import make_soup
from pawgrab.utils.url import resolve_url
from pawgrab.utils.url_safety import assert_public_url, site_of

logger = structlog.get_logger()
_MAX_QUEUE_SIZE = 5000
_CRAWL_CONCURRENCY = 3
_CRAWL_START_DELAY_S = (0.3, 1.0)
_MAX_CRAWL_DELAY_S = 30.0
_PAGE_ATTEMPTS = 2
_SITEMAP_LOOKUP_S = 30.0
_RETRY_DELAY_S = 3.0
_CANCEL_POLL_S = 1.0
_PERSIST_DELAYS_S = (1.0, 6.0)
_TRACKING_PARAM_RE = re.compile(r"^(?:utm_.+|gclid|fbclid|msclkid|mc_cid|mc_eid|igshid|yclid)$", re.IGNORECASE)
_HIDDEN_STYLE_RE = re.compile(r"display:none|visibility:hidden|opacity:0(?:\.0+)?(?:;|!|$)|(?:left|top):-\d{4,}")


def _host_key(url: str) -> str:
    """Host with ``www.`` and default ports removed."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return f"{host}:{parsed.port}" if parsed.port and parsed.port not in (80, 443) else host


def _same_site(a: str, b: str) -> bool:
    return site_of(urlparse(a).hostname or "") == site_of(urlparse(b).hostname or "")


def _dedupe_key(url: str) -> str:
    """One key for every spelling of a page's address."""
    parsed = urlparse(url)
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not _TRACKING_PARAM_RE.match(k)))
    return f"https://{_host_key(url)}{parsed.path.rstrip('/') or '/'}" + (f"?{query}" if query else "")


def _decoded(raw: str | None):
    """Decode an optional JSON argument; empty means None."""
    return orjson.loads(raw) if raw else None


async def _persist(func, *args, **kwargs):
    """Run a job-store call, retrying through a brief Redis outage."""
    for delay in _PERSIST_DELAYS_S:
        try:
            return await func(*args, **kwargs)
        except (OSError, RedisError) as exc:
            logger.warning("job_store_retry", op=getattr(func, "__name__", "?"), error=str(exc))
            await asyncio.sleep(delay)
    return await func(*args, **kwargs)


async def _emit(job_id: str, event: str, data: dict) -> None:
    """Publish a progress event, ignoring failures."""
    try:
        await publish_event(job_id, event, data)
    except Exception as exc:
        logger.debug("event_publish_failed", job_id=job_id, event_type=event, error=str(exc))


class _JobCancelledError(Exception):
    pass


async def _until_cancelled(prefix: str, job_id: str, work) -> None:
    """Await *work*, raising _JobCancelledError if the job is cancelled meanwhile."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            if await _persist(is_cancel_requested, prefix, job_id):
                raise _JobCancelledError
            await asyncio.wait({task}, timeout=_CANCEL_POLL_S)
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)


def _tracked(prefix: str):
    """Decorate a job so that it claims its queue entry and sends heartbeats while it runs."""

    async def keep_beating(job_id: str) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            with contextlib.suppress(OSError, RedisError):
                await beat(prefix, job_id)

    def decorate(job):
        @functools.wraps(job)
        async def run(ctx: dict, job_id: str, *args, **kwargs):
            run_id = ctx.get("job_id")
            if run_id is None:
                return await job(ctx, job_id, *args, **kwargs)
            if not await _persist(begin_run, prefix, job_id, run_id, ctx.get("job_try", 1)):
                logger.info("job_skipped", job_type=prefix, job_id=job_id, reason="expired or resumed elsewhere")
                return None
            heartbeat = asyncio.create_task(keep_beating(job_id))
            finished = False
            try:
                await job(ctx, job_id, *args, **kwargs)
                finished = True
            finally:
                heartbeat.cancel()
                with contextlib.suppress(OSError, RedisError):
                    await end_run(prefix, job_id, finished=finished)

        return run

    return decorate


def _slot(ctx: dict):
    """One of the worker's page slots, shared by all its jobs."""
    dispatcher = ctx.get("dispatcher")
    return dispatcher.slot() if dispatcher else contextlib.nullcontext()


def _soft_deadline() -> float:
    """Monotonic time at which a job should save its state, before arq kills it."""
    limit = settings.worker_job_timeout
    return time.monotonic() + limit - min(30, limit * 0.2)


def _is_hidden_link(tag) -> bool:
    """Whether an <a> is hidden by inline style or aria-hidden, as bot traps are."""
    for el in (tag, tag.parent):
        style = re.sub(r"\s+", "", (el.get("style") or "").lower()) if el is not None else ""
        if _HIDDEN_STYLE_RE.search(style):
            return True
    return tag.get("aria-hidden") == "true"


def _is_noindex_page(html: str) -> bool:
    """Whether a robots or googlebot meta tag says noindex."""
    try:
        soup = BeautifulSoup(html[:10_000], "html.parser")
        return any(meta.get("name", "").lower() in ("robots", "googlebot") and "noindex" in meta.get("content", "").lower() for meta in soup.find_all("meta", attrs={"name": True}))
    except Exception:
        return False


def _extract_links(
    html: str,
    base_url: str,
    seed_url: str,
    visited: set[str],
    url_filter: FilterChain | None = None,
    *,
    any_domain: bool = False,
) -> list[str]:
    """Collect the links of a page that a crawl may follow.

    @param visited set - dedupe keys of known URLs
    @param any_domain bool - leave the host check to url_filter
    """
    try:
        soup = make_soup(html)
    except Exception:
        return []
    base_tag = soup.find("base", href=True)
    if base_tag:
        base_url = resolve_url(base_url, base_tag["href"])
    links = []
    found: set[str] = set()
    for a_tag in soup.find_all("a", href=True):
        if _is_hidden_link(a_tag):
            continue
        try:
            href = resolve_url(base_url, a_tag["href"].strip()).split("#")[0]
            parsed = urlparse(href)
            key = _dedupe_key(href)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if key in visited or key in found:
            continue
        if not any_domain and _host_key(href) != _host_key(seed_url):
            continue
        if url_filter and not url_filter.accept(href):
            continue
        found.add(key)
        links.append(href)
    return links


def _build_filter_chain(
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
    include_path_patterns: list[str] | None = None,
    exclude_path_patterns: list[str] | None = None,
) -> FilterChain:
    """Build the URL filter chain of a crawl."""
    chain = FilterChain()
    if allowed_domains or blocked_domains:
        chain.add(
            DomainFilter(
                allowed_domains=allowed_domains,
                blocked_domains=blocked_domains,
            )
        )
    if include_path_patterns or exclude_path_patterns:
        chain.add(
            PathFilter(
                include_patterns=include_path_patterns,
                exclude_patterns=exclude_path_patterns,
            )
        )
    chain.add(ContentTypeFilter())
    chain.add(DuplicateFilter())
    return chain


class _CapturedPage:
    def __init__(self):
        self.result = None

    async def fire(self, event: str, **kwargs) -> None:
        if event == "after_fetch":
            self.result = kwargs["result"]


def _canonical_url(html: str, base_url: str) -> str | None:
    m = re.search(r"<link\b[^>]*\brel=[\"']?canonical\b[^>]*>", html[:200_000], re.IGNORECASE)
    href = re.search(r"\bhref=[\"']?([^\"'\s>]+)", m.group(0), re.IGNORECASE) if m else None
    if not href:
        return None
    try:
        canonical = resolve_url(base_url, href.group(1))
        _dedupe_key(canonical)
    except ValueError:
        return None
    return canonical


def _content_hash(response) -> str:
    text = " ".join((response.markdown or response.text or response.html or "").split())
    return hashlib.sha256(text.encode()).hexdigest() if text else ""


async def _crawl_pace(url: str) -> tuple[int, tuple[float, float]]:
    """Choose the crawl speed, honouring robots.txt Crawl-delay.

    @return tuple - (concurrent pages, (min, max) seconds between starts)
    """
    if settings.respect_robots:
        try:
            await assert_public_url(url)
            delay, _ = await crawl_hints(url)
        except Exception:
            delay = None
        if delay:
            delay = min(delay, _MAX_CRAWL_DELAY_S)
            return 1, (delay, delay)
    return _CRAWL_CONCURRENCY, _CRAWL_START_DELAY_S


async def _sitemap_urls(url: str, limit: int, host_of: str | None, url_filter: FilterChain) -> list[str]:
    from pawgrab.engine.sitemap import discover_urls

    try:
        async with asyncio.timeout(_SITEMAP_LOOKUP_S):
            urls, source = await discover_urls(url, limit=limit)
    except Exception as exc:
        logger.info("crawl_sitemap_failed", url=url, error=str(exc) or type(exc).__name__)
        return []
    if source != "sitemap":
        return []
    return [u for u in urls if (host_of is None or _host_key(u) == _host_key(host_of)) and url_filter.accept(u)]


@_tracked("crawl")
async def crawl_job(
    ctx: dict,
    job_id: str,
    url: str,
    max_pages: int,
    max_depth: int,
    formats_json: str,
    resume: bool = False,
    strategy_name: str = "bfs",
    allowed_domains: str | None = None,
    blocked_domains: str | None = None,
    include_path_patterns: str | None = None,
    exclude_path_patterns: str | None = None,
    keywords: str | None = None,
    include_metadata: bool = True,
):
    """Crawl a site, checkpointing to Redis so that a later run can continue.

    @param resume bool - restore the previous run's checkpoint
    """
    formats = [OutputFormat(f) for f in orjson.loads(formats_json)]
    browser_pool = ctx.get("browser_pool")
    proxy_pool = ctx.get("proxy_pool")
    domain_lists = {"allowed_domains": _decoded(allowed_domains), "blocked_domains": _decoded(blocked_domains)}
    domains = DomainFilter(**domain_lists)
    allowed = domains.allowed_domains is not None
    filter_chain = _build_filter_chain(
        **domain_lists,
        include_path_patterns=_decoded(include_path_patterns),
        exclude_path_patterns=_decoded(exclude_path_patterns),
    )
    strategy = get_strategy(strategy_name, keywords=_decoded(keywords))

    job_try = ctx.get("job_try", 1)
    deadline = _soft_deadline()
    visited: set[str] = set()
    scraped: set[str] = set()
    hashes: set[str] = set()
    canonicals: set[str] = set()
    attempts: dict[str, int] = {}
    in_flight: dict[asyncio.Task, tuple[str, int]] = {}
    pages_scraped = 0
    cookie_jar: dict[str, str] = {}
    job_error: str | None = None
    last_error: str | None = None
    root = url

    checkpoint = await _persist(load_checkpoint, job_id) if resume or job_try > 1 else None
    if checkpoint:
        visited = checkpoint["visited"]
        scraped = set(visited)
        for u, d in checkpoint["queue"]:
            strategy.add(u, d)
        pages_scraped = checkpoint["pages_scraped"]
        cookie_jar = checkpoint["cookie_jar"]
        logger.info("crawl_resumed_from_checkpoint", job_id=job_id, pages_scraped=pages_scraped, queue_size=len(strategy))
    else:
        previous = await _persist(get_job, job_id) if resume else None
        if resume and job_try == 1 and previous and previous.pages_scraped:
            pages_scraped = previous.pages_scraped
        else:
            if resume or job_try > 1:
                await _persist(clear_results, "crawl", job_id)
            strategy.add(url, 0)
    await _persist(update_job, "crawl", job_id, status=CrawlStatus.IN_PROGRESS, pages_scraped=pages_scraped)

    async def _save() -> None:
        pending = list(in_flight.values())
        await save_checkpoint(
            job_id,
            visited=visited - {_dedupe_key(u) for u, _ in pending},
            queue=pending + strategy.to_list(),
            pages_scraped=pages_scraped,
            cookie_jar=cookie_jar,
        )

    async def _scrape_page(page_url: str):
        page = _CapturedPage()
        async with _slot(ctx):
            response = await scrape_url(
                page_url,
                formats=formats,
                browser_pool=browser_pool,
                proxy_pool=proxy_pool,
                cookies=dict(cookie_jar) if cookie_jar and _same_site(page_url, root) else None,
                anonymous_cookies=True,
                cache_ttl=0,
                hooks=page,
                save=False,
            )
        return response, page.result

    async def _failed(page_url: str, depth: int, error: str, *, transient: bool) -> None:
        nonlocal last_error, next_start
        last_error = error
        key = _dedupe_key(page_url)
        attempts[key] = attempts.get(key, 0) + 1
        if transient and attempts[key] < _PAGE_ATTEMPTS:
            visited.discard(key)
            strategy.add(page_url, depth)
            next_start = max(next_start, time.monotonic() + _RETRY_DELAY_S)
            logger.info("crawl_page_retry", url=page_url, error=error)
            return
        logger.warning("crawl_fetch_failed", url=page_url, error=error)
        await _persist(append_result, "crawl", job_id, {"success": False, "url": page_url, "error": error})
        await _emit(job_id, "error", {"url": page_url, "error": error})

    async def _handle(task: asyncio.Task, page_url: str, depth: int) -> None:
        nonlocal pages_scraped, root, last_error
        exc = task.exception()
        if isinstance(exc, PermissionError):
            last_error = str(exc)
            logger.info("crawl_url_not_allowed", url=page_url, reason=last_error)
            await _emit(job_id, "error", {"url": page_url, "error": last_error})
            return
        if exc is not None:
            await _failed(page_url, depth, str(exc) or type(exc).__name__, transient=not isinstance(exc, UnsupportedContentError))
            return
        response, result = task.result()
        if not response.success or result is None:
            status = result.status_code if result else 0
            await _failed(page_url, depth, response.error or "Page could not be scraped", transient=status >= 500 or status == 429)
            return
        final_url = response.url or page_url
        final_key = _dedupe_key(final_url)
        if depth == 0:
            root = final_url
        elif not allowed and _host_key(final_url) != _host_key(root):
            logger.info("crawl_redirected_offsite", url=page_url, final_url=final_url)
            return
        elif allowed and not domains.accept(final_url):
            logger.info("crawl_redirected_to_excluded_domain", url=page_url, final_url=final_url)
            return
        content_hash = _content_hash(response)
        canonical = _canonical_url(result.html or "", final_url)
        canonical_key = _dedupe_key(canonical) if canonical else final_key
        same_page = content_hash in hashes and (canonical_key in scraped or final_key in canonicals)
        if final_key in scraped or same_page:
            logger.info("crawl_duplicate_skipped", url=page_url, final_url=final_url)
            return
        visited.add(final_key)
        scraped.add(final_key)
        hashes.add(content_hash)
        canonicals.add(canonical_key)
        if _same_site(final_url, root):
            cookie_jar.update(result.cookies)
        pages_scraped += 1
        stored = response.model_dump(exclude=None if include_metadata else {"metadata"})
        await _persist(append_result, "crawl", job_id, stored)
        save_later("crawl", page_url, stored, job_id=job_id)
        metrics.crawl_pages.inc()
        await _persist(update_job, "crawl", job_id, pages_scraped=pages_scraped)
        await _emit(job_id, "page_scraped", {"url": page_url, "pages_scraped": pages_scraped, "max_pages": max_pages})
        if depth < max_depth and len(strategy) < _MAX_QUEUE_SIZE:
            if _is_noindex_page(result.html):
                logger.debug("skipping_links_noindex_page", url=page_url)
            else:
                for href in _extract_links(result.html, final_url, root, visited, url_filter=filter_chain, any_domain=allowed):
                    if len(strategy) >= _MAX_QUEUE_SIZE:
                        break
                    strategy.add(href, depth + 1)

    sitemap_tried = False
    concurrency, delay_range = await _crawl_pace(url)
    next_start = 0.0
    last_saved = pages_scraped
    cancelled = out_of_time = False
    try:
        while True:
            if time.monotonic() > deadline:
                out_of_time = True
                break
            startable = not strategy.is_empty and len(in_flight) < concurrency and pages_scraped + len(in_flight) < max_pages
            wait = next_start - time.monotonic()
            if startable and wait <= 0:
                if await _persist(is_cancel_requested, "crawl", job_id):
                    cancelled = True
                    break
                current_url, depth = strategy.next()
                key = _dedupe_key(current_url)
                if key in visited:
                    continue
                visited.add(key)
                in_flight[asyncio.create_task(_scrape_page(current_url))] = (current_url, depth)
                next_start = time.monotonic() + random.uniform(*delay_range)
                continue
            if in_flight:
                done, _ = await asyncio.wait(in_flight, timeout=min(wait, 5.0) if startable else 5.0, return_when=asyncio.FIRST_COMPLETED)
                for task in [t for t in in_flight if t in done]:
                    page_url, depth = in_flight[task]
                    try:
                        await _handle(task, page_url, depth)
                    finally:
                        in_flight.pop(task, None)
                if pages_scraped - last_saved >= settings.checkpoint_interval:
                    last_saved = pages_scraped
                    await _persist(_save)
                    logger.debug("crawl_checkpoint_saved", job_id=job_id, pages=pages_scraped)
                continue
            if startable:
                await asyncio.sleep(min(wait, 5.0))
                continue
            if pages_scraped == 1 and max_pages > 1 and len(visited) <= 2 and not sitemap_tried:
                sitemap_tried = True
                for href in await _sitemap_urls(root, max_pages * 2, None if allowed else root, filter_chain):
                    strategy.add(href, 1)
                continue
            break
        if cancelled:
            logger.info("crawl_cancelled", job_id=job_id, pages_scraped=pages_scraped)
            await _persist(_save)
            await _persist(update_job, "crawl", job_id, status=CrawlStatus.CANCELLED)
            await _emit(job_id, "cancelled", {"pages_scraped": pages_scraped})
        elif out_of_time:
            await _persist(_save)
            if job_try < MAX_TRIES:
                logger.info("crawl_continues_in_new_run", job_id=job_id, pages_scraped=pages_scraped, job_try=job_try)
                raise Retry(defer=1)
            job_error = f"Crawl time limit reached after {pages_scraped} pages; pass resume_job_id to continue"
            await _persist(update_job, "crawl", job_id, status=CrawlStatus.FAILED, error=job_error)
            await _emit(job_id, "failed", {"error": job_error, "pages_scraped": pages_scraped})
        elif pages_scraped == 0 and last_error:
            job_error = f"No pages could be crawled: {last_error}"
            await _persist(update_job, "crawl", job_id, status=CrawlStatus.FAILED, error=job_error)
            await _persist(delete_checkpoint, job_id)
            await _emit(job_id, "failed", {"error": job_error, "pages_scraped": 0})
        else:
            await _persist(update_job, "crawl", job_id, status=CrawlStatus.COMPLETED)
            await _persist(delete_checkpoint, job_id)
            await _emit(job_id, "completed", {"pages_scraped": pages_scraped})
    except Retry:
        raise
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(_save(), timeout=5)
        except Exception as exc:
            logger.warning("crawl_checkpoint_failed", job_id=job_id, error=str(exc))
        raise
    except Exception as exc:
        job_error = str(exc) or type(exc).__name__
        logger.error("crawl_job_failed", job_id=job_id, error=job_error)
        await _persist(update_job, "crawl", job_id, status=CrawlStatus.FAILED, error=job_error)
        await _emit(job_id, "failed", {"error": job_error, "pages_scraped": pages_scraped})
        await _persist(_save)
        await record_dead_letter("crawl", job_id, job_error, meta={"url": url, "pages_scraped": pages_scraped})
    finally:
        for task in in_flight:
            task.cancel()
        if in_flight:
            await asyncio.wait(in_flight, timeout=5)
    webhook_url = await _persist(get_webhook_url, "crawl", job_id)
    if webhook_url:
        job_data = await get_job(job_id)
        await send_webhook(
            webhook_url,
            job_id=job_id,
            job_type="crawl",
            status=job_data.status.value if job_data else "unknown",
            pages_scraped=pages_scraped,
            error=job_error,
        )


async def _run_batch(ctx: dict, prefix: str, job_id: str, urls: list[str], work: Callable[[str], Awaitable[dict]], *, counter: str, concurrency: int) -> None:
    """Process each URL of a batch, storing results as they complete, then send the webhook.

    @param work callable - turns a URL into its result; an exception becomes a failed result
    @param counter str - job field that counts processed URLs
    """
    if ctx.get("job_try", 1) > 1 and not await _persist(is_cancel_requested, prefix, job_id):
        await _persist(clear_results, prefix, job_id)
    await _persist(update_job, prefix, job_id, status=CrawlStatus.IN_PROGRESS, **{counter: 0})
    deadline = _soft_deadline()
    processed = 0
    job_error: str | None = None
    status = CrawlStatus.COMPLETED
    store_lock = asyncio.Lock()
    sem = asyncio.Semaphore(concurrency)

    async def _process(url: str) -> None:
        nonlocal processed
        async with sem:
            try:
                result = await work(url)
                if result["success"]:
                    save_later(prefix, url, result, job_id=job_id)
            except Exception as exc:
                logger.warning(f"{prefix}_url_failed", url=url, error=str(exc))
                result = {"success": False, "url": url, "error": str(exc) or type(exc).__name__}
            async with store_lock:
                await _persist(append_result, prefix, job_id, result)
                processed += 1
                await _persist(update_job, prefix, job_id, **{counter: processed})

    async def _process_all() -> None:
        async with asyncio.TaskGroup() as group:
            for url in urls:
                group.create_task(_process(url))

    try:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            await _until_cancelled(prefix, job_id, _process_all())
    except _JobCancelledError:
        status = CrawlStatus.CANCELLED
        logger.info(f"{prefix}_cancelled", job_id=job_id, **{counter: processed})
    except Exception as exc:
        status = CrawlStatus.FAILED
        cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
        job_error = f"Batch time limit reached after {processed} of {len(urls)} URLs" if isinstance(cause, TimeoutError) else str(cause) or type(cause).__name__
        logger.error(f"{prefix}_job_failed", job_id=job_id, error=job_error)
    await _persist(update_job, prefix, job_id, status=status, error=job_error)
    webhook_url = await _persist(get_webhook_url, prefix, job_id)
    if webhook_url:
        await send_webhook(
            webhook_url,
            job_id=job_id,
            job_type=prefix,
            status=status.value,
            pages_scraped=processed,
            total_pages=len(urls),
            error=job_error,
        )


@_tracked("batch")
async def batch_scrape_job(ctx: dict, job_id: str, urls_json: str, formats_json: str, include_metadata: bool = True, wait_for_js: bool | None = None):
    """Scrape a list of URLs concurrently, storing results as they complete."""
    formats = [OutputFormat(f) for f in orjson.loads(formats_json)]

    async def _scrape(url: str) -> dict:
        async with _slot(ctx):
            response = await scrape_url(
                url,
                formats=formats,
                include_metadata=include_metadata,
                wait_for_js=wait_for_js,
                browser_pool=ctx.get("browser_pool"),
                proxy_pool=ctx.get("proxy_pool"),
                save=False,
            )
        return response.model_dump()

    await _run_batch(ctx, "batch", job_id, orjson.loads(urls_json), _scrape, counter="urls_scraped", concurrency=settings.max_concurrency)


def _decode_patterns(raw: str) -> dict[str, str] | str | None:
    """Undo the API's encoding: a JSON object of per-field patterns, or one bare regex."""
    try:
        decoded = orjson.loads(raw)
    except orjson.JSONDecodeError:
        return raw or None
    return decoded if isinstance(decoded, dict) else raw


@_tracked("batch_extract")
async def batch_extract_job(
    ctx: dict,
    job_id: str,
    urls_json: str,
    strategy: str,
    prompt: str,
    schema_hint_json: str,
    json_schema_json: str,
    selectors_json: str,
    xpath_json: str,
    patterns_raw: str,
):
    """Extract structured data from a list of URLs, one at a time."""
    browser_pool = ctx.get("browser_pool")
    schema_hint, json_schema = _decoded(schema_hint_json), _decoded(json_schema_json)
    selectors, xpath_queries = _decoded(selectors_json), _decoded(xpath_json)
    patterns = _decode_patterns(patterns_raw)

    async def _extract(url: str):
        if strategy == "llm":
            return await extract_from_url(
                url,
                prompt=prompt,
                schema_hint=schema_hint,
                json_schema=json_schema,
                browser_pool=browser_pool,
            )
        await guard_url(url)
        result = await fetch_page(url, browser_pool=browser_pool, proxy_pool=ctx.get("proxy_pool"))
        if result.challenge and result.challenge.detected:
            raise RuntimeError(f"Blocked by the site's bot protection ({result.challenge.challenge_type}, HTTP {result.status_code})")
        extractor = get_extractor(strategy, selectors=selectors, xpath_queries=xpath_queries, patterns=patterns)
        return extractor.extract(result.html)

    async def _extract_one(url: str) -> dict:
        metrics.extract_total.inc()
        try:
            async with _slot(ctx):
                data = await _extract(url)
            result = ExtractResponse(success=True, url=url, data=data).model_dump()
        except Exception:
            metrics.extract_failed.inc()
            raise
        metrics.extract_success.inc()
        return result

    await _run_batch(ctx, "batch_extract", job_id, orjson.loads(urls_json), _extract_one, counter="urls_extracted", concurrency=1)


async def run_schedules(ctx: dict) -> int:
    """Start the crawls whose cron time has come."""
    from pawgrab.engine.scheduler import run_due_schedules

    return await run_due_schedules(ctx["redis"])


async def reap_dead_jobs(ctx: dict) -> int:
    """Record, announce and notify jobs whose worker was killed on their last try."""

    async def finish(prefix: str, data: dict) -> None:
        job_id, error = data["job_id"], DEAD_ERROR
        done = int(data.get("pages_scraped") or data.get("urls_scraped") or data.get("urls_extracted") or 0)
        logger.error("job_lost_its_worker", job_type=prefix, job_id=job_id, tries=data.get("run_try"))
        await record_dead_letter(prefix, job_id, error, meta={"url": data.get("url"), "pages_scraped": done})
        await _emit(job_id, "failed", {"error": error, "pages_scraped": done})
        if data.get("webhook_url"):
            total = int(data["total_urls"]) if data.get("total_urls") else None
            await send_webhook(data["webhook_url"], job_id=job_id, job_type=prefix, status=CrawlStatus.FAILED.value, pages_scraped=done, total_pages=total, error=error)

    dead = await collect_dead_jobs()
    await asyncio.gather(*(finish(prefix, data) for prefix, data in dead))
    return len(dead)


async def startup(ctx: dict):
    """Start the resources that all jobs share."""
    logger.info("worker_started")
    from pawgrab.engine.plugins import load_plugins_from_config

    load_plugins_from_config()
    ctx["dispatcher"] = MemoryAdaptiveDispatcher()
    await ctx["dispatcher"].start()
    metrics.start()
    try:
        from pawgrab.engine.browser import BrowserPool

        pool = BrowserPool()
        await pool.start()
        ctx["browser_pool"] = pool
        logger.info("worker_browser_pool_started")
    except Exception as exc:
        logger.warning("worker_browser_pool_failed", error=str(exc))
    try:
        from pawgrab.engine.proxy_pool import ProxyPool

        proxy_pool = ProxyPool()
        await proxy_pool.start()
        ctx["proxy_pool"] = proxy_pool
        logger.info("worker_proxy_pool_started")
    except Exception as exc:
        logger.warning("worker_proxy_pool_failed", error=str(exc))


async def shutdown(ctx: dict):
    logger.info("worker_stopping")
    proxy_pool = ctx.get("proxy_pool")
    if proxy_pool:
        await proxy_pool.stop()
    pool = ctx.get("browser_pool")
    if pool:
        await pool.stop()
    await close_sessions()
    if dispatcher := ctx.get("dispatcher"):
        await dispatcher.stop()
    await drain()
    await metrics.stop()
    logger.info("worker_stopped")


class WorkerSettings:
    functions = [crawl_job, batch_scrape_job, batch_extract_job]
    cron_jobs = [
        cron(run_schedules, second=0, max_tries=1, timeout=50),
        cron(reap_dead_jobs, second=30, max_tries=1, timeout=90),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = None
    max_jobs = settings.worker_max_jobs
    max_tries = MAX_TRIES
    job_timeout = settings.worker_job_timeout


try:
    WorkerSettings.redis_settings = RedisSettings.from_dsn(settings.redis_url)
except Exception as exc:
    logger.warning("worker_redis_settings_failed", error=str(exc), redis_url=settings.redis_url)
