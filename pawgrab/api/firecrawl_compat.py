from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import orjson
import structlog
from bs4 import BeautifulSoup
from fastapi import APIRouter, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection

from pawgrab.ai import extractor
from pawgrab.api.batch import start_batch_scrape
from pawgrab.api.crawl import start_crawl
from pawgrab.api.map import map_site
from pawgrab.api.search import SEARCH_CONCURRENCY
from pawgrab.api.search import search as native_search
from pawgrab.config import settings
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.diagnostics import _llm_capability
from pawgrab.engine.hooks import HookManager
from pawgrab.engine.media import extract_all_media
from pawgrab.engine.metrics import metrics
from pawgrab.engine.robots import is_allowed
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.batch import BatchScrapeRequest as NativeBatchRequest
from pawgrab.models.common import JobStatus, OutputFormat
from pawgrab.models.crawl import CrawlRequest as NativeCrawlRequest
from pawgrab.models.firecrawl_compat import (
    MAX_CRAWL_DEPTH,
    MAX_CRAWL_PAGES,
    MAX_MAP_LINKS,
    MAX_TIMEOUT_MS,
    BatchScrapeRequest,
    CrawlRequest,
    MapRequest,
    ScrapeOptions,
    ScrapeRequest,
    SearchRequest,
    valid_url,
)
from pawgrab.models.map import MapRequest as NativeMapRequest
from pawgrab.models.scrape import ActionType, PageAction, ScrapeResponse
from pawgrab.models.search import SearchRequest as NativeSearchRequest
from pawgrab.queue import manager
from pawgrab.queue.pool import JOB_ID_RE
from pawgrab.queue.worker import _CRAWL_CONCURRENCY
from pawgrab.utils.url_safety import SSRFError, assert_public_url

logger = structlog.get_logger()

_PAGE_SIZE = 100
_NATIVE_SEARCH_PAGE = 10
_WATCH_POLL_S = 1.0
_BASE64_IMAGE_RE = re.compile(r"(!\[.*?\])\(data:image/.*?;base64,.*?\)")
_DOCUMENT_SEGMENT_RE = re.compile(r"\.[A-Za-z0-9]{2,}$")
_ACTIVE = (JobStatus.QUEUED, JobStatus.IN_PROGRESS)
_HEAD_TAGS = {
    "keywords": "keywords",
    "robots": "robots",
    "author": "author",
    "og:title": "ogTitle",
    "og:description": "ogDescription",
    "og:url": "ogUrl",
    "og:image": "ogImage",
    "og:audio": "ogAudio",
    "og:determiner": "ogDeterminer",
    "og:locale": "ogLocale",
    "og:site_name": "ogSiteName",
    "og:video": "ogVideo",
    "article:published_time": "publishedTime",
    "article:modified_time": "modifiedTime",
    "article:tag": "articleTag",
    "article:section": "articleSection",
}


class CompatError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        self.status, self.code, self.message, self.details = status, code, message, details
        super().__init__(message)


def _private_url() -> CompatError:
    return CompatError(400, "BAD_REQUEST", "URL targets a private, loopback, or reserved address")


def _robots_blocked() -> CompatError:
    return CompatError(403, ErrorCode.ROBOTS_BLOCKED.value, "Blocked by robots.txt")


def _error_response(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"success": False, "code": code, "error": message}
    if details is not None:
        body["details"] = details
    return JSONResponse(status_code=status, content=body)


def _validation_response(exc: RequestValidationError | ValidationError) -> JSONResponse:
    skip = 1 if isinstance(exc, RequestValidationError) else 0
    issues = [{"code": e["type"], "path": [str(p) for p in e["loc"][skip:]], "message": e["msg"].removeprefix("Value error, ")} for e in exc.errors()]
    unknown = [i["path"][-1] for i in issues if i["code"] == "extra_forbidden" and i["path"]]
    if unknown:
        message = f"Unrecognized key in body: {', '.join(unknown)}"
    else:
        message = "; ".join(f"{'.'.join(i['path'])}: {i['message']}" if i["path"] else i["message"] for i in issues)
    return _error_response(400, "BAD_REQUEST", message or "Bad Request", issues)


def _pawgrab_error(exc: PawgrabError) -> JSONResponse:
    """Restate a native error with a code and status the Firecrawl SDKs handle."""
    if exc.code == ErrorCode.TIMEOUT:
        return _error_response(408, "SCRAPE_TIMEOUT", exc.message)
    if exc.code == ErrorCode.VALIDATION_ERROR:
        return _error_response(400, "BAD_REQUEST", exc.message)
    return _error_response(500 if exc.status_code == 502 else exc.status_code, exc.code.value, exc.message, exc.details)


class FirecrawlRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except CompatError as exc:
                return _error_response(exc.status, exc.code, exc.message, exc.details)
            except (RequestValidationError, ValidationError) as exc:
                return _validation_response(exc)
            except PawgrabError as exc:
                return _pawgrab_error(exc)
            except HTTPException as exc:
                return _error_response(exc.status_code, "BAD_REQUEST", str(exc.detail))
            except (RedisError, ConnectionError) as exc:
                logger.error("compat_queue_unavailable", path=request.url.path, error=str(exc))
                return _pawgrab_error(PawgrabError.queue_unavailable())
            except Exception as exc:
                logger.error("compat_unhandled_error", path=request.url.path, error=str(exc))
                return _error_response(500, "UNKNOWN_ERROR", "Internal server error")

        return handle


router = APIRouter(prefix="/v2", tags=["Firecrawl compatibility"], route_class=FirecrawlRoute, include_in_schema=False)


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None}


def _head_metadata(html: str, base_url: str) -> dict[str, Any]:
    """Read the page metadata Firecrawl reports from the head tags."""
    found: dict[str, Any] = {}
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all("meta", content=True):
        key = _HEAD_TAGS.get((tag.get("property") or tag.get("name") or "").lower())
        if key and tag["content"]:
            found.setdefault(key, tag["content"])
    description = soup.find("meta", attrs={"name": "description"}, content=True)
    if soup.title and soup.title.get_text(strip=True):
        found["title"] = soup.title.get_text(strip=True)
    if description and description["content"]:
        found["description"] = description["content"]
    if soup.html and soup.html.get("lang"):
        found["language"] = soup.html["lang"]
    icon = soup.find("link", rel=lambda rel: rel and "icon" in rel, href=True)
    if icon:
        found["favicon"] = urljoin(base_url, icon["href"])
    return found


def _document(response: ScrapeResponse, *, source_url: str | None = None, head: dict[str, Any] | None = None, strip_images: bool = True) -> dict[str, Any]:
    """Build a Firecrawl Document from a Pawgrab response.

    @param head dict - metadata that overrides the extracted values
    """
    meta = response.metadata
    metadata = {"sourceURL": source_url or response.url, "url": response.url}
    if meta:
        status = meta.status_code
        metadata.update(
            _compact(
                {
                    "title": meta.title or None,
                    "description": meta.description or None,
                    "language": meta.language or None,
                    "author": meta.author,
                    "statusCode": status,
                    "error": HTTPStatus(status).phrase if status >= 400 and status in HTTPStatus._value2member_map_ else None,
                }
            )
        )
        if meta.publish_date:
            metadata["publishedTime"] = meta.publish_date
    metadata.update(head or {})
    markdown = response.markdown
    if markdown and strip_images:
        markdown = _BASE64_IMAGE_RE.sub(r"\1(<Base64-Image-Removed>)", markdown)
    return _compact({"markdown": markdown, "html": response.html, "metadata": metadata, "warning": " ".join(response.warnings) or None})


def _llm_configured() -> bool:
    return any(_llm_capability(name)["status"] != "off" for name in (settings.llm_provider, settings.llm_fallback_provider) if name)


def _strict_schema(schema: Any) -> Any:
    """Copy a JSON schema with every object closed and all its properties required."""
    if isinstance(schema, list):
        return [_strict_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _strict_schema(v) for k, v in schema.items() if k != "default"}
    if isinstance(schema.get("properties"), dict):
        out["properties"] = {name: _strict_schema(sub) for name, sub in schema["properties"].items()}
        out["additionalProperties"] = False
        out["required"] = list(schema["properties"])
    return out


async def _add_llm_formats(document: dict[str, Any], options: ScrapeOptions, markdown: str) -> list[str]:
    """Fill in the json, summary and answer fields.

    @return list - a warning for each format left empty
    """
    json_format, question, summary = options.format("json"), options.format("question"), options.format("summary")
    warnings = []
    try:
        if json_format:
            prompt = json_format.prompt or "Extract the information described by the schema from the page."
            metrics.extract_total.inc()
            try:
                document["json"] = await extractor.get_provider().extract(markdown, prompt, None, json_schema=_strict_schema(json_format.json_schema))
            except Exception:
                metrics.extract_failed.inc()
                raise
            metrics.extract_success.inc()
        if question or summary:
            enriched = await extractor.enrich_scrape(markdown, summary=bool(summary), question=question.prompt if question else None)
            document.update(enriched)
            if question and "answer" not in enriched:
                warnings.append("The page does not contain an answer to the question.")
            if summary and "summary" not in enriched:
                warnings.append("No summary could be generated for the page.")
    except Exception as exc:
        logger.error("compat_llm_failed", error=str(exc))
        raise CompatError(500, "UNKNOWN_ERROR", f"LLM extraction failed: {type(exc).__name__}") from exc
    return warnings


def _fetch_error(exc: Exception) -> CompatError:
    """Map a fetch failure to the Firecrawl error code the SDKs branch on."""
    text = f"{type(exc).__name__} {exc}".lower()
    if "resolve host" in text or "name_not_resolved" in text or "dnserror" in text:
        return CompatError(200, "SCRAPE_DNS_RESOLUTION_ERROR", "DNS resolution failed for the requested hostname")
    if "ssl" in text or "certificate" in text or "err_cert" in text:
        return CompatError(500, "SCRAPE_SSL_ERROR", "Could not establish a secure connection to the site")
    return CompatError(500, "SCRAPE_ALL_ENGINES_FAILED", f"Failed to fetch URL: {type(exc).__name__}")


def _remove_elements(html: str, selector: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for element in soup.select(selector):
        if not element.decomposed:
            element.decompose()
    return str(soup)


def _require_server_support(options: ScrapeOptions) -> None:
    """Refuse options this server's configuration cannot honour."""
    kinds = {f.type for f in options.formats}
    if kinds & {"json", "summary", "question"} and not _llm_configured():
        raise CompatError(400, "LLM_NOT_CONFIGURED", "The json, summary and question formats need an LLM provider configured on the Pawgrab server")
    if options.skip_tls_verification and not settings.allow_insecure_ssl:
        raise CompatError(400, "BAD_REQUEST", "skipTlsVerification needs PAWGRAB_ALLOW_INSECURE_SSL=true on the Pawgrab server")


def _ignored_options(options: ScrapeOptions) -> list[str]:
    """Warnings for accepted options that change nothing here."""
    warnings = []
    if options.proxy in ("stealth", "enhanced"):
        warnings.append("proxy tiers are chosen by the Pawgrab server; the requested tier was ignored.")
    if not options.block_ads:
        warnings.append("blockAds=false was ignored; ad and tracker hosts are always blocked in the browser.")
    if options.fast_mode:
        warnings.append("fastMode was ignored.")
    if not options.store_in_cache and settings.index_enabled:
        warnings.append("storeInCache=false does not disable Pawgrab's content index; set PAWGRAB_INDEX_ENABLED=false on the server.")
    return warnings


async def _scrape_document(url: str, options: ScrapeOptions) -> dict[str, Any]:
    """Scrape one URL with Pawgrab and return it as a Firecrawl Document."""
    _require_server_support(options)
    kinds = {f.type for f in options.formats}
    actions = list(options.actions or [])
    if isinstance(options.wait_for, str):
        actions.insert(0, PageAction(type=ActionType.WAIT_FOR, selector=options.wait_for))
    elif options.wait_for:
        actions.insert(0, PageAction(type=ActionType.WAIT, amount=options.wait_for))
    screenshot = options.format("screenshot")

    pool, proxy_pool = await try_browser_pool(), await try_proxy_pool()
    if pool is None and (screenshot or actions):
        raise CompatError(503, ErrorCode.BROWSER_UNAVAILABLE.value, "Browser unavailable: screenshot, waitFor and actions need a running browser")

    main_content = options.only_main_content or bool(options.include_tags)
    exclude = ", ".join(options.exclude_tags or [])
    fetched: dict[str, Any] = {}

    async def capture(*, result, **_: Any) -> None:
        fetched.update(html=result.html or "", headers=result.resp_headers or {}, pdf=result.content_bytes is not None)
        if exclude and not main_content and result.html:
            result.html = await asyncio.to_thread(_remove_elements, result.html, exclude)

    hooks = HookManager()
    hooks.register("after_fetch", capture)

    formats = [OutputFormat.MARKDOWN]
    if "html" in kinds or options.include_tags:
        formats.append(OutputFormat.HTML)
    timeout = min(options.timeout, MAX_TIMEOUT_MS, settings.max_timeout)
    try:
        response = await scrape_url(
            url,
            formats=formats,
            timeout=timeout,
            headers=options.headers,
            actions=actions or None,
            screenshot=screenshot is not None,
            screenshot_fullpage=bool(screenshot and screenshot.full_page),
            css_selector=", ".join(options.include_tags or []) or None,
            excluded_selector=exclude or None,
            only_main_content=main_content,
            cache_ttl=0,
            browser_pool=pool,
            proxy_pool=proxy_pool,
            hooks=hooks,
        )
    except SSRFError:
        raise _private_url() from None
    except PermissionError:
        raise _robots_blocked() from None
    except TimeoutError:
        raise CompatError(408, "SCRAPE_TIMEOUT", f"Scrape timed out after {timeout}ms") from None
    except Exception as exc:
        logger.error("compat_scrape_failed", url=url, error=str(exc))
        raise _fetch_error(exc) from exc
    if not response.success:
        raise CompatError(500, "SCRAPE_ALL_ENGINES_FAILED", response.error or "The page could not be scraped")

    raw_html = fetched.get("html", "")
    head = await asyncio.to_thread(_head_metadata, raw_html, response.url) if raw_html else {}
    content_type = next((v for k, v in fetched.get("headers", {}).items() if k.lower() == "content-type"), None)
    head.update(_compact({"contentType": content_type}), cacheState="miss")
    document = _document(response, source_url=url, head=head, strip_images=options.remove_base64_images)
    warnings = list(response.warnings)

    if kinds & {"links", "images"}:
        page = (response.html or "") if options.include_tags else await asyncio.to_thread(_remove_elements, raw_html, exclude) if exclude else raw_html
        media = await asyncio.to_thread(extract_all_media, page, response.url)
        if links := options.format("links"):
            unique = {link["href"]: link["text"] for link in reversed(media["links"])}
            ordered = list(reversed(unique))
            document["links"] = ordered
            if links.include_text:
                document["linksWithText"] = [{"url": href, "text": unique[href]} for href in ordered]
        if "images" in kinds:
            document["images"] = list(dict.fromkeys(image["src"] for image in media["images"]))
    if "rawHtml" in kinds:
        document["rawHtml"] = raw_html
        if fetched.get("pdf"):
            warnings.append("rawHtml is empty because the URL is a PDF.")
    if screenshot:
        if response.screenshot_base64:
            document["screenshot"] = f"data:image/png;base64,{response.screenshot_base64}"
        else:
            warnings.append("The screenshot could not be captured.")
    if kinds & {"json", "summary", "question"}:
        warnings += await _add_llm_formats(document, options, response.markdown or "")
    if not options.remove_base64_images:
        warnings.append("removeBase64Images=false keeps embedded images that survive content extraction; use rawHtml to get all of them.")
    if pool is None:
        warnings.append("Browser unavailable: the page was fetched without JavaScript rendering.")
    if options.timeout > timeout:
        warnings.append(f"timeout was capped at {timeout}ms.")
    warnings += _ignored_options(options)
    if any(a.type == ActionType.EXECUTE_JS for a in options.actions or []):
        warnings.append("JavaScript actions ran, but their return values are not reported.")
    if "markdown" not in kinds:
        document.pop("markdown", None)
    if "html" not in kinds:
        document.pop("html", None)
    if warnings:
        document["warning"] = " ".join(warnings)
    return document


@router.post("/scrape")
async def scrape(req: ScrapeRequest):
    """Scrape one URL."""
    return JSONResponse({"success": True, "data": await _scrape_document(req.url, req)})


def _reject_job_options(options: ScrapeOptions) -> None:
    blockers = options.job_blockers()
    if blockers:
        raise CompatError(
            400,
            "BAD_REQUEST",
            f"Not supported by Pawgrab in crawl and batch jobs, only in /v2/scrape: {', '.join(blockers)}. Jobs return markdown and html with default options.",
        )


def _job_warnings(options: ScrapeOptions) -> list[str]:
    ignored = ["The scrape timeout option is not applied to crawl and batch jobs."] if "timeout" in options.model_fields_set else []
    return ignored + _ignored_options(options)


def _native_formats(options: ScrapeOptions) -> list[OutputFormat]:
    return [OutputFormat(f.type) for f in options.formats] or [OutputFormat.MARKDOWN]


def _scope_pattern(url: str) -> str | None:
    """Regex for the start path and everything below it, or None for the whole site."""
    path = urlsplit(url).path
    trimmed = path.rstrip("/")
    if not trimmed:
        return None
    if not path.endswith("/"):
        parent, _, last = path.rpartition("/")
        if _DOCUMENT_SEGMENT_RE.search(last):
            return f"^{re.escape(parent)}/" if parent else None
    return f"^{re.escape(trimmed)}(?:/|$)"


def _native_crawl(req: CrawlRequest) -> tuple[NativeCrawlRequest, list[str]]:
    """Translate a crawl request, with warnings for what does not carry over."""
    include = req.include_paths
    scope = None if req.crawl_entire_domain else _scope_pattern(req.url)
    if scope:
        include = [f"(?={scope})(?=.*(?:{p}))" for p in include] or [scope]
    warnings = _job_warnings(req.scrape_options)
    if req.sitemap == "skip":
        warnings.append("The sitemap may still be read if the start page has no links.")
    else:
        warnings.append("Pages are found by following links; the sitemap is read only if the start page has none.")
    if req.max_concurrency and req.max_concurrency < _CRAWL_CONCURRENCY:
        warnings.append(f"maxConcurrency was not applied; the crawler fetches up to {_CRAWL_CONCURRENCY} pages at once.")
    if req.limit is None:
        warnings.append(f"No limit was given, so Pawgrab's maximum of {MAX_CRAWL_PAGES} pages applies.")
    if req.max_discovery_depth is None:
        warnings.append(f"Discovery depth is limited to {MAX_CRAWL_DEPTH}.")
    start_only = req.max_discovery_depth == 0
    native = NativeCrawlRequest(
        url=req.url,
        max_pages=1 if start_only else req.limit or MAX_CRAWL_PAGES,
        max_depth=req.max_discovery_depth or (1 if start_only else MAX_CRAWL_DEPTH),
        formats=_native_formats(req.scrape_options),
        include_path_patterns=include or None,
        exclude_path_patterns=req.exclude_paths or None,
    )
    return native, warnings


async def _save_warnings(prefix: str, job_id: str, warnings: list[str]) -> None:
    if not warnings:
        return
    try:
        await manager.update_job(prefix, job_id, compat_warnings=orjson.dumps(warnings).decode())
    except Exception as exc:
        logger.warning("compat_warnings_not_saved", job_id=job_id, error=str(exc))


async def _assert_public(url: str) -> None:
    try:
        await assert_public_url(url)
    except SSRFError:
        raise _private_url() from None


def _job_url(request: HTTPConnection, path: str, job_id: str) -> str:
    return f"{str(request.base_url).rstrip('/')}/v2/{path}/{job_id}"


@router.post("/crawl")
async def crawl(req: CrawlRequest, request: Request):
    """Start a crawl job."""
    _reject_job_options(req.scrape_options)
    await _assert_public(req.url)
    if not await is_allowed(req.url):
        raise _robots_blocked()
    native, warnings = _native_crawl(req)
    job = await start_crawl(native)
    await _save_warnings("crawl", job.job_id, warnings)
    return {"success": True, "id": job.job_id, "url": _job_url(request, "crawl", job.job_id)}


@router.post("/batch/scrape")
async def batch_scrape(req: BatchScrapeRequest, request: Request):
    """Start a batch scrape job."""
    _reject_job_options(req)

    async def check(url: str) -> str | None:
        try:
            checked = valid_url(url)
            await assert_public_url(checked)
        except (ValueError, SSRFError):
            return None
        return checked

    checked = await asyncio.gather(*(check(url) for url in req.urls))
    invalid = [url for url, ok in zip(req.urls, checked, strict=True) if ok is None]
    urls = [url for url in checked if url]
    if invalid and not req.ignore_invalid_urls:
        raise CompatError(400, "BAD_REQUEST", f"Invalid URL(s): {', '.join(invalid)}")
    if not urls:
        raise CompatError(400, "BAD_REQUEST", "No valid URLs provided")
    warnings = _job_warnings(req)
    if req.max_concurrency and req.max_concurrency < settings.max_concurrency:
        warnings.append(f"maxConcurrency was not applied; the Pawgrab worker scrapes up to {settings.max_concurrency} URLs at once.")
    job = await start_batch_scrape(NativeBatchRequest(urls=urls, formats=_native_formats(req)))
    await _save_warnings("batch", job.job_id, warnings)
    body = {"success": True, "id": job.job_id, "url": _job_url(request, "batch/scrape", job.job_id)}
    if req.ignore_invalid_urls:
        body["invalidURLs"] = invalid
    return body


async def _load_job(getter, job_id: str, skip: int = 0, limit: int = _PAGE_SIZE):
    """Load a job and its results from any offset.

    @param getter callable - native getter, which reads whole pages
    @return tuple - (job, results)
    """
    if not JOB_ID_RE.match(job_id):
        raise CompatError(400, "BAD_REQUEST", "Invalid job ID")
    page, offset = skip // limit + 1, skip % limit
    job = await getter(job_id, page=page, limit=limit)
    if job is None:
        raise CompatError(404, ErrorCode.RESOURCE_NOT_FOUND.value, "Job not found")
    results = job.results[offset:]
    if offset and job.has_next:
        following = await getter(job_id, page=page + 1, limit=limit)
        results += following.results[:offset] if following else []
    return job, results


def _job_getter(prefix: str):
    return manager.get_job if prefix == "crawl" else manager.get_batch_job


async def _job_status(request: HTTPConnection, prefix: str, path: str, job_id: str, skip: int, limit: int | None) -> dict[str, Any]:
    getter, count = _job_getter(prefix), "pages_scraped" if prefix == "crawl" else "urls_scraped"
    size = min(limit if limit is not None else _PAGE_SIZE, _PAGE_SIZE)
    job, results = await _load_job(getter, job_id, skip, max(size, 1))
    if size == 0:
        results = []
    redis, key = await manager.get_redis(), manager._key(prefix, job_id)
    saved, ttl = await redis.hget(key, "compat_warnings"), await redis.ttl(key)
    cancelling = job.status in _ACTIVE and await manager.is_cancel_requested(prefix, job_id)
    status = "cancelled" if cancelling else "scraping" if job.status in _ACTIVE else job.status.value

    warnings = orjson.loads(saved) if saved else []
    if job.error:
        warnings.insert(0, job.error)
    if status == "completed" and not job.total_results:
        warnings.insert(0, "No page could be scraped.")
    completed = getattr(job, count)
    seen = skip + len(results)
    body: dict[str, Any] = {
        "success": True,
        "status": status,
        "completed": completed,
        "total": job.total_urls if prefix == "batch" else completed,
        "creditsUsed": 0,
        "expiresAt": datetime.fromtimestamp(time.time() + max(ttl, 0), UTC).isoformat().replace("+00:00", "Z"),
        "data": [_document(r) for r in results if r.success],
    }
    if size and (status == "scraping" or (job.total_results or 0) > seen):
        body["next"] = f"{_job_url(request, path, job_id)}?skip={seen}" + (f"&limit={size}" if limit is not None else "")
    if warnings:
        body["warning"] = " ".join(warnings)
    return body


_Skip = Query(default=0, ge=0)
_Limit = Query(default=None, ge=0)


@router.get("/crawl/active")
async def active_crawls():
    """Answer that listing active crawls is not implemented."""
    await unsupported("crawl/active")


@router.get("/crawl/{job_id}")
async def crawl_status(job_id: str, request: Request, skip: int = _Skip, limit: int | None = _Limit):
    """Return crawl progress and a page of results."""
    return JSONResponse(await _job_status(request, "crawl", "crawl", job_id, skip, limit))


async def _cancel(prefix: str, job_id: str) -> dict[str, Any]:
    job, _ = await _load_job(_job_getter(prefix), job_id, limit=1)
    if job.status == JobStatus.CANCELLED or await manager.cancel_job(prefix, job_id):
        return {"success": True, "status": "cancelled"}
    name = "Crawl" if prefix == "crawl" else "Batch"
    raise CompatError(409, "BAD_REQUEST", f"{name} is already completed" if job.status != JobStatus.FAILED else f"{name} has already failed")


@router.delete("/crawl/{job_id}")
async def crawl_cancel(job_id: str):
    """Cancel a crawl; the worker stops before its next page."""
    return await _cancel("crawl", job_id)


@router.get("/batch/scrape/{job_id}")
async def batch_status(job_id: str, request: Request, skip: int = _Skip, limit: int | None = _Limit):
    """Return batch progress and a page of results."""
    return JSONResponse(await _job_status(request, "batch", "batch/scrape", job_id, skip, limit))


@router.delete("/batch/scrape/{job_id}")
async def batch_cancel(job_id: str):
    """Cancel a batch; results that are already stored are kept."""
    return await _cancel("batch", job_id)


async def _new_documents(prefix: str, job_id: str, skip: int) -> tuple[list[dict[str, Any]], int]:
    """Read the documents stored after the first *skip* results.

    @return tuple - (documents, number of results stored now)
    """
    documents = []
    while True:
        job, results = await _load_job(_job_getter(prefix), job_id, skip)
        skip += len(results)
        documents += [_document(r) for r in results if r.success]
        if len(results) < _PAGE_SIZE:
            return documents, min(skip, job.total_results or 0)


async def _send_progress(ws: WebSocket, prefix: str, job_id: str) -> None:
    """Send what the job has so far, each new document, and finally the whole job."""
    seen, started = 0, False
    while True:
        body = await _job_status(ws, prefix, "", job_id, 0, 0)
        finished = body["status"] != "scraping"
        documents, seen = await _new_documents(prefix, job_id, 0 if finished else seen)
        if finished or not started:
            await ws.send_json({"type": "catchup", "data": {**body, "data": documents}})
        else:
            for document in documents:
                await ws.send_json({"type": "document", "data": document})
        if finished:
            await ws.send_json({"type": "done"})
            return
        started = True
        await asyncio.sleep(_WATCH_POLL_S)


async def _until_disconnect(ws: WebSocket) -> None:
    while (await ws.receive())["type"] != "websocket.disconnect":
        pass


async def accept_watcher(ws: WebSocket) -> None:
    """Accept a watcher, echoing the subprotocol its client offered."""
    offered = ws.scope.get("subprotocols") or [None]
    await ws.accept(subprotocol=offered[0])


async def refuse_watcher(ws: WebSocket, message: str) -> None:
    """Accept a watcher, then end it with an error and a final failed status."""
    await accept_watcher(ws)
    await ws.send_json({"type": "error", "error": message})
    await ws.send_json({"type": "catchup", "data": {"success": False, "status": "failed", "completed": 0, "total": 0, "data": []}})
    await ws.close(1008)


async def _watch(ws: WebSocket, prefix: str, job_id: str) -> None:
    """Serve an SDK watcher until its job ends or it disconnects."""
    try:
        await _load_job(_job_getter(prefix), job_id, limit=1)
    except CompatError as exc:
        await refuse_watcher(ws, exc.message)
        return
    except Exception as exc:
        logger.error("compat_watch_failed", job_id=job_id, error=str(exc))
        await accept_watcher(ws)
        await ws.close(1011)
        return
    await accept_watcher(ws)
    progress, gone = asyncio.create_task(_send_progress(ws, prefix, job_id)), asyncio.create_task(_until_disconnect(ws))
    try:
        await asyncio.wait({progress, gone}, timeout=settings.sse_max_duration, return_when=asyncio.FIRST_COMPLETED)
        failure = progress.exception() if progress.done() else None
        if failure:
            logger.warning("compat_watch_failed", job_id=job_id, error=str(failure))
        if not gone.done():
            await ws.close(1011 if failure else 1000)
    finally:
        progress.cancel()
        gone.cancel()


@router.websocket("/crawl/{job_id}")
async def watch_crawl(ws: WebSocket, job_id: str):
    """Push crawl progress to the SDK's watcher."""
    await _watch(ws, "crawl", job_id)


@router.websocket("/batch/scrape/{job_id}")
async def watch_batch(ws: WebSocket, job_id: str):
    """Push batch progress to the SDK's watcher."""
    await _watch(ws, "batch", job_id)


async def _job_errors(prefix: str, job_id: str) -> dict[str, Any]:
    failed, page = [], 1
    while True:
        job, results = await _load_job(_job_getter(prefix), job_id, (page - 1) * _PAGE_SIZE)
        failed += [r for r in results if not r.success]
        if not job.has_next:
            break
        page += 1
    blocked = [r.url for r in failed if "robots.txt" in (r.error or "")]
    errors = [{"id": f"{job_id}-{i}", "url": r.url, "error": r.error or "Unknown error"} for i, r in enumerate(failed) if r.url not in blocked]
    return {"errors": errors, "robotsBlocked": blocked}


@router.get("/crawl/{job_id}/errors")
async def crawl_errors(job_id: str):
    """List the pages of a crawl that could not be scraped."""
    body = await _job_errors("crawl", job_id)
    return {**body, "warning": "Links skipped because of robots.txt are not recorded by the crawler, so robotsBlocked may be incomplete."}


@router.get("/batch/scrape/{job_id}/errors")
async def batch_errors(job_id: str):
    """List the URLs of a batch that could not be scraped."""
    return await _job_errors("batch", job_id)


def _within_seconds(timeout_ms: int | None):
    return asyncio.timeout(timeout_ms / 1000 if timeout_ms else None)


@router.post("/map")
async def map_urls(req: MapRequest):
    """List the URLs of a site."""
    await _assert_public(req.url)
    try:
        async with _within_seconds(req.timeout):
            found = await map_site(NativeMapRequest(url=req.url, include_subdomains=req.include_subdomains, limit=MAX_MAP_LINKS, search=req.search))
    except TimeoutError:
        raise CompatError(408, "MAP_TIMEOUT", f"Map timed out after {req.timeout}ms") from None
    if req.sitemap == "only" and found.source != "sitemap":
        return {"success": True, "id": str(uuid.uuid4()), "links": [], "warning": "The site has no sitemap."}

    host = (urlsplit(req.url).hostname or "").removeprefix("www.")
    base_path = urlsplit(req.url).path.rstrip("/") if req.filter_by_path else ""
    links: dict[str, None] = {}
    for url in found.urls:
        parts = urlsplit(url)
        link_host = parts.hostname or ""
        if link_host.removeprefix("www.") != host and not (req.include_subdomains and link_host.endswith(f".{host}")):
            continue
        path = parts.path.rstrip("/")
        if base_path and path != base_path and not path.startswith(f"{base_path}/"):
            continue
        links.setdefault(urldefrag(url.split("?")[0] if req.ignore_query_parameters else url).url)
    body: dict[str, Any] = {"success": True, "id": str(uuid.uuid4()), "links": [{"url": url} for url in list(links)[: req.limit]]}
    if found.source != "sitemap":
        body["warning"] = "The site has no sitemap, so only links on the given page are listed."
    return body


_SEARCH_CATEGORY = {"web": "general", "news": "news", "images": "images"}
_TIME_RANGE = {"qdr:d": "day", "qdr:w": "week", "qdr:m": "month", "qdr:y": "year"}


def _search_item(source: str, item: dict[str, Any], position: int) -> dict[str, Any]:
    base = {"title": item.get("title"), "url": item["link"], "position": position}
    if source == "web":
        base["description"] = item.get("snippet")
    else:
        base["imageUrl"] = item.get("thumbnail") or None
    if source == "news":
        base["snippet"] = item.get("snippet")
    return _compact(base)


async def _search_source(req: SearchRequest, source: str) -> list[dict[str, Any]]:
    """Collect up to the requested number of results from one source, page by page."""
    found: dict[str, dict] = {}
    pages = -(-req.limit // _NATIVE_SEARCH_PAGE) + (2 if req.include_domains or req.exclude_domains else 0)
    for page in range(1, pages + 1):
        result = await native_search(
            NativeSearchRequest(
                query=req.query,
                num_results=_NATIVE_SEARCH_PAGE,
                page=page,
                time_range=_TIME_RANGE.get(req.tbs or ""),
                safesearch=2 if req.safe else 0,
                region=f"{req.country}-{req.lang}".lower(),
                category=_SEARCH_CATEGORY[source],
                include_domains=req.include_domains,
                exclude_domains=req.exclude_domains,
                scrape=False,
            )
        )
        before = len(found)
        for item in result.search_results:
            found.setdefault(item["link"], item)
        if len(found) >= req.limit or (len(found) == before and not (req.include_domains or req.exclude_domains)):
            break
    return [_search_item(source, item, i) for i, item in enumerate(list(found.values())[: req.limit], start=1)]


async def _scrape_results(items: list[dict[str, Any]], options: ScrapeOptions) -> list[str]:
    """Scrape each search result into its item.

    @return list - a warning for each page that failed
    """
    sem = asyncio.Semaphore(SEARCH_CONCURRENCY)
    warnings: list[str] = []

    async def scrape_one(item: dict[str, Any]) -> None:
        async with sem:
            try:
                item.update(await _scrape_document(item["url"], options))
            except CompatError as exc:
                warnings.append(f"Could not scrape {item['url']}: {exc.message}.")

    await asyncio.gather(*(scrape_one(item) for item in items))
    return warnings


@router.post("/search")
async def search(req: SearchRequest):
    """Search the web, optionally scraping each result."""
    warnings: list[str] = []
    if req.scrape_options:
        _require_server_support(req.scrape_options)
    try:
        async with _within_seconds(req.timeout):
            data = {source: await _search_source(req, source) for source in req.sources}
            if req.scrape_options:
                pages = [item for source in ("web", "news") for item in data.get(source, [])]
                warnings += await _scrape_results(pages, req.scrape_options)
    except TimeoutError:
        raise CompatError(408, "SCRAPE_TIMEOUT", f"Search timed out after {req.timeout}ms") from None
    short = [source for source, items in data.items() if len(items) < req.limit]
    if short:
        warnings.insert(0, f"Fewer results than the requested limit were found for: {', '.join(short)}.")
    if not any(data.values()):
        warnings.insert(1, "No results at all can also mean the search engine is rate-limiting this server.")
    if req.highlights:
        warnings.append("highlights is not supported; descriptions are the search engine's own snippets.")
    body: dict[str, Any] = {"success": True, "data": data, "creditsUsed": 0, "id": str(uuid.uuid4())}
    if warnings:
        body["warning"] = " ".join(warnings)
    return JSONResponse(body)


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def unsupported(path: str):
    """Answer every other Firecrawl endpoint with a clear error."""
    raise CompatError(501, "NOT_IMPLEMENTED", f"Pawgrab does not implement the Firecrawl endpoint /v2/{path}")
