from __future__ import annotations

import asyncio
import contextlib
import functools
import random
import re
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import orjson
import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from arq.worker import Retry, func
from bs4 import BeautifulSoup
from redis.exceptions import RedisError

from pawgrab.ai.extractor import extract_from_url
from pawgrab.config import settings
from pawgrab.engine import access, api_keys
from pawgrab.engine.bulk_scrape import is_personal, scrape_arguments, scrape_page
from pawgrab.engine.crawl_scope import dedupe_key as _dedupe_key
from pawgrab.engine.crawl_scope import host_key as _host_key
from pawgrab.engine.crawl_strategy import get_strategy
from pawgrab.engine.diff import content_hash
from pawgrab.engine.dispatcher import MemoryAdaptiveDispatcher
from pawgrab.engine.documents.service import fill_html
from pawgrab.engine.extractors import get_extractor
from pawgrab.engine.fetcher import UnsupportedContentError, close_sessions, fetch_page
from pawgrab.engine.hooks import ResultCapture
from pawgrab.engine.job_events import JobNotifier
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
    SlowPatternError,
)
from pawgrab.engine.webhook import retry_delivery, send_webhook
from pawgrab.engine.webhook_log import claim_due
from pawgrab.models.batch import BatchOptions
from pawgrab.models.common import OutputFormat
from pawgrab.models.crawl import CrawlOptions, CrawlStatus, SitemapMode
from pawgrab.models.extract import ExtractResponse
from pawgrab.models.scrape import ScrapeOptions
from pawgrab.queue.agent_jobs import run_agent_job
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
    is_cancel_requested,
    load_checkpoint,
    publish_event,
    record_dead_letter,
    report_worker,
    save_checkpoint,
    update_job,
)
from pawgrab.queue.records import append_errors, error_entry, get_field, load_done, mark_started, renew_tries
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import make_soup
from pawgrab.utils.url import MAX_URL_CHARS, resolve_url
from pawgrab.utils.url_safety import assert_public_url, shares_credentials, site_of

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
_HIDDEN_STYLE_RE = re.compile(r"display:none|visibility:hidden|opacity:0(?:\.0+)?(?:;|!|$)|(?:left|top):-\d{4,}")


def _same_site(a: str, b: str) -> bool:
    return site_of(urlparse(a).hostname or "") == site_of(urlparse(b).hostname or "")


def _decoded(raw: str | None):
    """Decode an optional JSON argument; empty means None."""
    return orjson.loads(raw) if raw else None


def _formats(options: ScrapeOptions, formats_json: str) -> list[OutputFormat]:
    """The formats of a job's page options, or else those of its request."""
    return options.formats if "formats" in options.model_fields_set else [OutputFormat(f) for f in orjson.loads(formats_json)]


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


class _ResultsFullError(Exception):
    pass


async def _notifier(prefix: str, job_id: str) -> JobNotifier:
    events = _decoded(await _persist(get_field, prefix, job_id, "webhook_events"))
    return JobNotifier(await _persist(get_field, prefix, job_id, "webhook_url"), events, job_id=job_id, job_type=prefix, send=send_webhook)


async def _time_left(prefix: str, job_id: str, limit: int | None = None) -> tuple[float, bool]:
    """Monotonic time at which a job must end for good, counted from its first run.

    @return tuple - (that time, whether this is the first run)
    """
    started, first = await _persist(mark_started, prefix, job_id)
    allowed = min(limit or settings.max_job_duration, settings.max_job_duration)
    return time.monotonic() + allowed - (time.time() - started), first


async def _until_cancelled(prefix: str, job_id: str, work):
    """Await *work* and return its result, raising _JobCancelledError if the job is cancelled meanwhile."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            if await _persist(is_cancel_requested, prefix, job_id):
                raise _JobCancelledError
            await asyncio.wait({task}, timeout=_CANCEL_POLL_S)
        return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)


def _as_owner(prefix: str, job):
    """Run a job under the limits of the API key that created it, or fail it if that key is gone."""

    @functools.wraps(job)
    async def run(ctx: dict, job_id: str, *args, **kwargs):
        owner = await _persist(get_field, prefix, job_id, "owner")
        key = await _persist(api_keys.get, owner) if owner else None
        if owner and key is None:
            error = "The API key of this job was revoked or has expired"
            logger.warning("job_refused_key_inactive", job_type=prefix, job_id=job_id, key_id=owner)
            await _persist(update_job, prefix, job_id, status=CrawlStatus.FAILED, error=error)
            await _emit(job_id, "failed", {"error": error})
            return None
        with access.acting_as(key):
            return await job(ctx, job_id, *args, **kwargs)

    return run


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
                    await end_run(prefix, job_id, finished=finished, run_id=run_id)

        return _as_owner(prefix, run)

    return decorate


@contextlib.asynccontextmanager
async def _slot(ctx: dict):
    """One of the worker's page slots, shared by all its jobs, within the limit of the job's API key."""
    dispatcher = ctx.get("dispatcher")
    async with access.page_slot(), dispatcher.slot() if dispatcher else contextlib.nullcontext():
        yield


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
    key_of: Callable[[str], str] = _dedupe_key,
    limit: int = _MAX_QUEUE_SIZE,
) -> list[str]:
    """Collect the links of a page that a crawl may follow.

    @param visited set - dedupe keys of known URLs
    @param any_domain bool - leave the host check to url_filter
    @param key_of callable - dedupe key of a URL
    """
    try:
        soup = make_soup(html)
    except Exception:
        return []
    base_tag = soup.find("base", href=True)
    if base_tag and len(base_tag["href"]) <= MAX_URL_CHARS:
        base_url = resolve_url(base_url, base_tag["href"])
    links = []
    found: set[str] = set()
    for a_tag in soup.find_all("a", href=True):
        if len(links) >= limit:
            break
        if len(a_tag["href"]) > MAX_URL_CHARS or _is_hidden_link(a_tag):
            continue
        try:
            href = resolve_url(base_url, a_tag["href"].strip()).split("#")[0]
            parsed = urlparse(href)
            key = key_of(href)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.netloc or len(href) > MAX_URL_CHARS:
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
    key_of: Callable[[str], str] = _dedupe_key,
    documents: bool = False,
) -> FilterChain:
    """Build the URL filter chain of a crawl.

    @param documents bool - also follow links to files that can be read as text
    """
    return FilterChain(
        [
            DomainFilter(allowed_domains, blocked_domains),
            PathFilter(include_path_patterns, exclude_path_patterns),
            ContentTypeFilter(documents),
            DuplicateFilter(key_of),
        ]
    )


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


async def _crawl_pace(url: str, max_concurrency: int | None = None, pause: float | None = None) -> tuple[int, tuple[float, float]]:
    """Choose the crawl speed, honouring robots.txt Crawl-delay.

    @param pause float - seconds the caller wants between starts
    @return tuple - (concurrent pages, (min, max) seconds between starts)
    """
    if settings.respect_robots:
        try:
            await assert_public_url(url)
            delay, _ = await crawl_hints(url)
        except Exception:
            delay = None
        if delay:
            delay = max(min(delay, _MAX_CRAWL_DELAY_S), pause or 0)
            return 1, (delay, delay)
    concurrency = min(max_concurrency or (1 if pause else _CRAWL_CONCURRENCY), settings.max_concurrency)
    if pause is not None:
        return concurrency, (pause, pause)
    low, high = _CRAWL_START_DELAY_S
    speedup = max(1.0, concurrency / _CRAWL_CONCURRENCY)
    return concurrency, (low / speedup, high / speedup)


async def _sitemap_urls(url: str, limit: int, host_of: str | None, url_filter: FilterChain, *, budget: float) -> list[str]:
    from pawgrab.engine.sitemap import discover_urls

    try:
        async with asyncio.timeout(budget):
            urls, source = await discover_urls(url, limit=limit, sitemap=SitemapMode.ONLY, accept=url_filter.accept)
    except SlowPatternError:
        raise
    except Exception as exc:
        logger.info("crawl_sitemap_failed", url=url, error=str(exc) or type(exc).__name__)
        return []
    if source != "sitemap":
        return []
    return [u for u in urls if host_of is None or _host_key(u) == _host_key(host_of)]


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
    profile: str | None = None,
):
    """Crawl a site by the options stored with the job, checkpointing to Redis so that a later run can continue.

    @param resume bool - restore the previous run's checkpoint
    @param profile str - saved browser profile to use on every page
    """
    options = CrawlOptions.model_validate_json(await _persist(get_field, "crawl", job_id, "options") or "{}")
    page_options = options.scrape_options
    formats = _formats(page_options, formats_json)
    include_metadata = include_metadata and page_options.include_metadata
    key_of = functools.partial(_dedupe_key, ignore_query=options.ignore_query_parameters, similar=options.dedupe_similar_urls)
    max_queue = max(_MAX_QUEUE_SIZE, 2 * max_pages)
    own_cookies = page_options.cookies or {}
    profile = profile or page_options.profile
    browser_pool = ctx.get("browser_pool")
    proxy_pool = ctx.get("proxy_pool")
    domain_lists = {"allowed_domains": _decoded(allowed_domains), "blocked_domains": _decoded(blocked_domains)}
    domains = DomainFilter(**domain_lists)
    allowed = domains.allowed_domains is not None
    build_filter = functools.partial(
        _build_filter_chain,
        **domain_lists,
        include_path_patterns=_decoded(include_path_patterns),
        exclude_path_patterns=_decoded(exclude_path_patterns),
        key_of=key_of,
        documents=page_options.document is not None,
    )
    filter_chain = build_filter()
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
    seeding = False
    job_error: str | None = None
    last_error: str | None = None
    stop_reason: str | None = None
    results_full = False
    final_status = CrawlStatus.COMPLETED
    root = url
    notifier = await _notifier("crawl", job_id)
    ends_at, first_run = await _time_left("crawl", job_id, options.max_duration)

    checkpoint = await _persist(load_checkpoint, job_id) if resume or job_try > 1 else None
    if checkpoint:
        visited = checkpoint["visited"]
        scraped = set(visited)
        for u, d in checkpoint["queue"]:
            filter_chain.filters[-1].accept(u)
            strategy.add(u, d)
        pages_scraped = checkpoint["pages_scraped"]
        cookie_jar = checkpoint["cookie_jar"]
        root = checkpoint.get("root") or url
        logger.info("crawl_resumed_from_checkpoint", job_id=job_id, pages_scraped=pages_scraped, queue_size=len(strategy))
    else:
        previous = await _persist(get_job, job_id) if resume else None
        if resume and job_try == 1 and previous and previous.pages_scraped:
            pages_scraped = previous.pages_scraped
        else:
            if resume or job_try > 1:
                await _persist(clear_results, "crawl", job_id)
            seeding = options.sitemap in (SitemapMode.INCLUDE, SitemapMode.ONLY)
            if options.sitemap != SitemapMode.ONLY:
                strategy.add(url, 0)
    pages_before = pages_scraped
    await _persist(update_job, "crawl", job_id, status=CrawlStatus.IN_PROGRESS, pages_scraped=pages_scraped)
    if first_run:
        await notifier.started()

    async def _save() -> None:
        if seeding:
            return
        pending = list(in_flight.values())
        await save_checkpoint(
            job_id,
            visited=visited - {key_of(u) for u, _ in pending},
            queue=pending + strategy.to_list(),
            pages_scraped=pages_scraped,
            cookie_jar=cookie_jar,
            root=root,
        )

    async def _scrape_page(page_url: str):
        page = ResultCapture()
        cookies = {**(own_cookies if shares_credentials(url, page_url) else {}), **(cookie_jar if _same_site(page_url, root) else {})}
        async with _slot(ctx):
            response = await scrape_page(
                page_url,
                page_options,
                scrape=scrape_url,
                **scrape_arguments(page_options, page_url, home=url, profile=profile),
                formats=formats,
                browser_pool=browser_pool,
                proxy_pool=proxy_pool,
                cookies=cookies or None,
                anonymous_cookies=not (profile or is_personal(page_options)),
                cache_ttl=0,
                hooks=page,
                save=False,
            )
        return response, page.result

    async def _store(result: dict) -> None:
        nonlocal results_full
        stored = await _persist(append_result, "crawl", job_id, result)
        results_full = results_full or (stored or 0) > settings.max_job_result_bytes

    async def _failed(page_url: str, depth: int, error: str | Exception, *, transient: bool, status_code: int = 0) -> None:
        nonlocal last_error, next_start
        cause, error = error, str(error) or type(error).__name__
        last_error = error
        key = key_of(page_url)
        attempts[key] = attempts.get(key, 0) + 1
        if transient and attempts[key] < _PAGE_ATTEMPTS:
            visited.discard(key)
            strategy.add(page_url, depth)
            next_start = max(next_start, time.monotonic() + _RETRY_DELAY_S)
            logger.info("crawl_page_retry", url=page_url, error=error)
            return
        logger.warning("crawl_fetch_failed", url=page_url, error=error)
        result = {"success": False, "url": page_url, "error": error}
        await _store(result)
        await _persist(append_errors, "crawl", job_id, error_entry(page_url, cause, status_code))
        await _emit(job_id, "error", {"url": page_url, "error": error})
        await notifier.page(result, pages_scraped)

    async def _handle(task: asyncio.Task, page_url: str, depth: int) -> None:
        nonlocal pages_scraped, root, last_error
        exc = task.exception()
        if isinstance(exc, PermissionError):
            last_error = str(exc)
            logger.info("crawl_url_not_allowed", url=page_url, reason=last_error)
            await _persist(append_errors, "crawl", job_id, error_entry(page_url, exc))
            await _emit(job_id, "error", {"url": page_url, "error": last_error})
            return
        if exc is not None:
            await _failed(page_url, depth, exc, transient=not isinstance(exc, UnsupportedContentError))
            return
        response, result = task.result()
        if not response.success or result is None:
            status = result.status_code if result else 0
            await _failed(page_url, depth, response.error or "Page could not be scraped", transient=status >= 500 or status == 429, status_code=status)
            return
        final_url = response.url or page_url
        final_key = key_of(final_url)
        if depth == 0:
            root = final_url
        elif not allowed and _host_key(final_url) != _host_key(root):
            logger.info("crawl_redirected_offsite", url=page_url, final_url=final_url)
            return
        elif allowed and not domains.accept(final_url):
            logger.info("crawl_redirected_to_excluded_domain", url=page_url, final_url=final_url)
            return
        text_hash = content_hash(" ".join((response.markdown or response.text or response.html or "").split()))
        canonical = _canonical_url(result.html or "", final_url)
        canonical_key = key_of(canonical) if canonical else final_key
        same_page = text_hash in hashes and (canonical_key in scraped or final_key in canonicals)
        if final_key in scraped or same_page:
            logger.info("crawl_duplicate_skipped", url=page_url, final_url=final_url)
            return
        visited.add(final_key)
        scraped.add(final_key)
        hashes.add(text_hash)
        canonicals.add(canonical_key)
        if not profile and _same_site(final_url, root):
            cookie_jar.update({k: v for k, v in result.cookies.items() if own_cookies.get(k) != v})
        pages_scraped += 1
        stored = response.model_dump(exclude=None if include_metadata else {"metadata"})
        await _store(stored)
        if not profile:
            save_later("crawl", page_url, stored, job_id=job_id)
        metrics.crawl_pages.inc()
        await _persist(update_job, "crawl", job_id, pages_scraped=pages_scraped)
        await _emit(job_id, "page_scraped", {"url": page_url, "pages_scraped": pages_scraped, "max_pages": max_pages})
        await notifier.page(stored, pages_scraped)
        if depth < max_depth and len(strategy) < max_queue and options.sitemap != SitemapMode.ONLY:
            if _is_noindex_page(result.html):
                logger.debug("skipping_links_noindex_page", url=page_url)
            else:
                room = max_queue - len(strategy)
                for href in await asyncio.to_thread(_extract_links, result.html, final_url, root, visited, url_filter=filter_chain, any_domain=allowed, key_of=key_of, limit=room):
                    strategy.add(href, depth + 1)

    async def _end(status: CrawlStatus, error: str | None = None) -> None:
        """Store and announce how the crawl ended."""
        nonlocal final_status, job_error
        final_status, job_error = status, error
        await _persist(update_job, "crawl", job_id, status=status, error=error, stop_reason=stop_reason if status == CrawlStatus.COMPLETED else None)
        await _emit(job_id, status.value, {**({"error": error} if error else {}), "pages_scraped": pages_scraped})

    async def _add_sitemap() -> bool:
        """Queue the sitemap's pages.

        @return bool - False if the job was cancelled or ran out of time first
        """
        end = min(deadline, ends_at)
        budget = max(0.0, min(_SITEMAP_LOOKUP_S * (3 if options.sitemap else 1), end - time.monotonic()))
        try:
            found = await _until_cancelled("crawl", job_id, _sitemap_urls(root, min(max_pages * 2, max_queue), None if allowed else root, build_filter(), budget=budget))
        except _JobCancelledError:
            return False
        for href in found:
            if filter_chain.filters[-1].accept(href):
                strategy.add(href, 1)
        return time.monotonic() < end

    sitemap_tried = options.sitemap is not None
    concurrency, delay_range = await _crawl_pace(url, options.max_concurrency, options.delay)
    next_start = 0.0
    last_saved = pages_scraped
    next_poll = 0.0
    cancelled = out_of_time = False
    try:
        if seeding:
            seeding = not await _add_sitemap()
            if strategy.is_empty and not seeding:
                last_error = "The site has no sitemap with pages this crawl may visit"
        while True:
            if time.monotonic() >= next_poll:
                if await _persist(is_cancel_requested, "crawl", job_id):
                    cancelled = True
                    break
                next_poll = time.monotonic() + _CANCEL_POLL_S
            if results_full or time.monotonic() > ends_at:
                stop_reason = "result_size" if results_full else "max_duration"
                break
            if time.monotonic() > deadline:
                out_of_time = True
                break
            startable = not strategy.is_empty and len(in_flight) < concurrency and pages_scraped + len(in_flight) < max_pages
            wait = next_start - time.monotonic()
            if startable and wait <= 0:
                current_url, depth = strategy.next()
                key = key_of(current_url)
                if key in visited:
                    continue
                visited.add(key)
                in_flight[asyncio.create_task(_scrape_page(current_url))] = (current_url, depth)
                next_start = time.monotonic() + random.uniform(*delay_range)
                continue
            if in_flight:
                done, _ = await asyncio.wait(in_flight, timeout=min(wait, _CANCEL_POLL_S) if startable else _CANCEL_POLL_S, return_when=asyncio.FIRST_COMPLETED)
                for task in [t for t in in_flight if t in done]:
                    page_url, depth = in_flight[task]
                    try:
                        await _handle(task, page_url, depth)
                    finally:
                        in_flight.pop(task, None)
                if pages_scraped - last_saved >= max(settings.checkpoint_interval, pages_scraped // 50):
                    last_saved = pages_scraped
                    await _persist(_save)
                    logger.debug("crawl_checkpoint_saved", job_id=job_id, pages=pages_scraped)
                continue
            if startable:
                await asyncio.sleep(min(wait, _CANCEL_POLL_S))
                continue
            if pages_scraped == 1 and max_pages > 1 and len(visited) <= 2 and not sitemap_tried:
                sitemap_tried = True
                if not await _add_sitemap():
                    next_poll = 0.0
                continue
            if pages_scraped >= max_pages and not strategy.is_empty:
                stop_reason = "max_pages"
            break
        if cancelled:
            logger.info("crawl_cancelled", job_id=job_id, pages_scraped=pages_scraped)
            await _persist(_save)
            await _end(CrawlStatus.CANCELLED)
        elif out_of_time:
            await _persist(_save)
            if (pages_scraped > pages_before and await renew_tries(ctx, "crawl", job_id)) or job_try < MAX_TRIES:
                logger.info("crawl_continues_in_new_run", job_id=job_id, pages_scraped=pages_scraped, job_try=job_try)
                raise Retry(defer=1)
            await _end(CrawlStatus.FAILED, f"Crawl time limit reached after {pages_scraped} pages; pass resume_job_id to continue")
        elif pages_scraped == 0 and (last_error or stop_reason):
            await _persist(delete_checkpoint, job_id)
            await _end(CrawlStatus.FAILED, f"No pages could be crawled: {last_error or 'max_duration was reached first'}")
        else:
            await (_persist(_save) if stop_reason else _persist(delete_checkpoint, job_id))
            await _end(CrawlStatus.COMPLETED)
    except Retry:
        raise
    except asyncio.CancelledError:
        notifier.stop()
        try:
            await asyncio.wait_for(_save(), timeout=5)
        except Exception as exc:
            logger.warning("crawl_checkpoint_failed", job_id=job_id, error=str(exc))
        raise
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        logger.error("crawl_job_failed", job_id=job_id, error=error)
        await _end(CrawlStatus.FAILED, error)
        await _persist(_save)
        await record_dead_letter("crawl", job_id, error, meta={"url": url, "pages_scraped": pages_scraped})
    finally:
        for task in in_flight:
            task.cancel()
        if in_flight:
            await asyncio.wait(in_flight, timeout=5)
        await notifier.flush()
    await notifier.finish(final_status.value, pages_scraped=pages_scraped, error=job_error)


async def _run_batch(ctx: dict, prefix: str, job_id: str, urls: list[str], work: Callable[[str], Awaitable[dict]], *, counter: str, concurrency: int, save: bool = True) -> None:
    """Process each URL of a batch, storing results as they complete, then send the webhook.

    @param work callable - turns a URL into its result; an exception becomes a failed result
    @param counter str - job field that counts processed URLs
    @param save bool - copy results to the storage backend
    """
    done = await _persist(load_done, prefix, job_id) if ctx.get("job_try", 1) > 1 else set()
    await _persist(update_job, prefix, job_id, status=CrawlStatus.IN_PROGRESS, **{counter: len(done)})
    notifier = await _notifier(prefix, job_id)
    ends_at, first_run = await _time_left(prefix, job_id)
    if first_run:
        await notifier.started()
    deadline = _soft_deadline()
    processed = len(done)
    job_error: str | None = None
    status = CrawlStatus.COMPLETED
    store_lock = asyncio.Lock()
    remaining = ((position, url) for position, url in enumerate(urls) if position not in done)

    async def _process(position: int, url: str) -> None:
        nonlocal processed
        error = None
        try:
            result = await work(url)
            if result["success"]:
                if save:
                    save_later(prefix, url, result, job_id=job_id)
            else:
                error = error_entry(url, result.get("error") or "Page could not be scraped", (result.get("metadata") or {}).get("status_code"))
        except Exception as exc:
            logger.warning(f"{prefix}_url_failed", url=url, error=str(exc))
            result = {"success": False, "url": url, "error": str(exc) or type(exc).__name__}
            error = error_entry(url, exc)
        async with store_lock:
            stored = await _persist(append_result, prefix, job_id, result, done=position)
            if error:
                await _persist(append_errors, prefix, job_id, error)
            processed += 1
            await _persist(update_job, prefix, job_id, **{counter: processed})
        await notifier.page(result, processed, len(urls))
        if (stored or 0) > settings.max_job_result_bytes and processed < len(urls):
            raise _ResultsFullError(f"Result storage limit reached after {processed} of {len(urls)} URLs")

    async def _process_some() -> None:
        for position, url in remaining:
            await _process(position, url)

    async def _process_all() -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(urls))):
                group.create_task(_process_some())

    try:
        async with asyncio.timeout(max(0.0, min(deadline, ends_at) - time.monotonic())):
            await _until_cancelled(prefix, job_id, _process_all())
    except _JobCancelledError:
        status = CrawlStatus.CANCELLED
        logger.info(f"{prefix}_cancelled", job_id=job_id, **{counter: processed})
    except Exception as exc:
        status = CrawlStatus.FAILED
        cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
        if isinstance(cause, TimeoutError) and time.monotonic() < ends_at and processed > len(done) and await renew_tries(ctx, prefix, job_id):
            logger.info(f"{prefix}_continues_in_new_run", job_id=job_id, processed=processed)
            await notifier.flush()
            raise Retry(defer=1) from exc
        job_error = f"Batch time limit reached after {processed} of {len(urls)} URLs" if isinstance(cause, TimeoutError) else str(cause) or type(cause).__name__
        logger.error(f"{prefix}_job_failed", job_id=job_id, error=job_error)
    except asyncio.CancelledError:
        notifier.stop()
        raise
    await _persist(update_job, prefix, job_id, status=status, error=job_error)
    await notifier.finish(status.value, pages_scraped=processed, total_pages=len(urls), error=job_error)


@_tracked("batch")
async def batch_scrape_job(ctx: dict, job_id: str, urls_json: str, formats_json: str, include_metadata: bool = True, wait_for_js: bool | None = None):
    """Scrape a list of URLs concurrently, storing results as they complete."""
    options = BatchOptions.model_validate_json(await _persist(get_field, "batch", job_id, "options") or "{}")
    page_options = options.scrape_options
    chosen = page_options.model_fields_set
    formats = _formats(page_options, formats_json)
    fallback = {"include_metadata": include_metadata, "wait_for_js": wait_for_js}
    shared = {k: v for k, v in fallback.items() if k not in chosen}

    async def _scrape(url: str) -> dict:
        async with _slot(ctx):
            response = await scrape_page(
                url,
                page_options,
                scrape=scrape_url,
                **{**scrape_arguments(page_options, url), **shared},
                formats=formats,
                cookies=page_options.cookies,
                cache_ttl=page_options.cache_ttl,
                browser_pool=ctx.get("browser_pool"),
                proxy_pool=ctx.get("proxy_pool"),
                save=False,
            )
        return response.model_dump()

    await _run_batch(
        ctx,
        "batch",
        job_id,
        orjson.loads(urls_json),
        _scrape,
        counter="urls_scraped",
        concurrency=min(options.max_concurrency or settings.max_concurrency, settings.max_concurrency),
        save=not page_options.profile,
    )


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
        await fill_html(result)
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


@_tracked("agent")
async def agent_job(ctx: dict, job_id: str, request_json: str):
    """Run a research agent, storing its steps as they happen."""
    await run_agent_job(ctx, job_id, request_json)


async def run_schedules(ctx: dict) -> int:
    """Start the crawls whose cron time has come."""
    from pawgrab.engine.scheduler import run_due_schedules

    with contextlib.suppress(OSError, RedisError):
        await report_worker()
    return await run_due_schedules(ctx["redis"])


async def monitor_job(ctx: dict, monitor_id: str, run_id: str) -> None:
    """Carry out one run of a monitor, then send its webhook events."""
    from pawgrab.engine.monitors import deliver_events, execute_run

    async with _slot(ctx):
        events = await execute_run(monitor_id, run_id, browser_pool=ctx.get("browser_pool"), proxy_pool=ctx.get("proxy_pool"))
    await deliver_events(events)


async def run_monitors(ctx: dict) -> int:
    """Queue the monitors whose time has come."""
    from pawgrab.engine.monitors import run_due_monitors

    return await run_due_monitors(ctx["redis"])


async def send_monitor_events(ctx: dict) -> None:
    """Retry webhook events that were not accepted."""
    from pawgrab.engine.monitors import deliver_due_events

    await deliver_due_events()


async def reap_dead_jobs(ctx: dict) -> int:
    """Record, announce and notify jobs whose worker was killed on their last try."""

    async def finish(prefix: str, data: dict) -> None:
        job_id, error = data["job_id"], DEAD_ERROR
        done = int(data.get("pages_scraped") or data.get("urls_scraped") or data.get("urls_extracted") or 0)
        logger.error("job_lost_its_worker", job_type=prefix, job_id=job_id, tries=data.get("run_try"))
        await record_dead_letter(prefix, job_id, error, meta={"url": data.get("url"), "pages_scraped": done})
        await _emit(job_id, "failed", {"error": error, "pages_scraped": done})
        total = int(data["total_urls"]) if data.get("total_urls") else None
        send = functools.partial(send_webhook, owner=data.get("owner", ""))
        notifier = JobNotifier(data.get("webhook_url"), _decoded(data.get("webhook_events")), job_id=job_id, job_type=prefix, send=send)
        await notifier.finish(CrawlStatus.FAILED.value, pages_scraped=done, total_pages=total, error=error)

    dead = await collect_dead_jobs()
    await asyncio.gather(*(finish(prefix, data) for prefix, data in dead))
    return len(dead)


async def retry_webhooks(ctx: dict) -> int:
    """Try again the webhook deliveries whose turn has come."""
    due = await claim_due()
    await asyncio.gather(*(retry_delivery(delivery) for delivery in due))
    return len(due)


async def startup(ctx: dict):
    """Start the resources that all jobs share."""
    logger.info("worker_started")
    from pawgrab.engine.plugins import load_plugins_from_config

    load_plugins_from_config()
    with contextlib.suppress(OSError, RedisError):
        await report_worker()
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
    functions = [crawl_job, batch_scrape_job, batch_extract_job, agent_job, func(monitor_job, keep_result=0)]
    cron_jobs = [
        cron(run_schedules, second=0, max_tries=1, timeout=50),
        cron(reap_dead_jobs, second=30, max_tries=1, timeout=90),
        cron(run_monitors, second=5, max_tries=1, timeout=50),
        cron(send_monitor_events, second=20, max_tries=1, timeout=300),
        cron(retry_webhooks, second=45, max_tries=1, timeout=settings.webhook_timeout + 30),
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
