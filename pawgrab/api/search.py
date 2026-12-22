import asyncio
from urllib.parse import urlparse

import structlog
from fastapi import APIRouter

from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine import index as content_index
from pawgrab.engine.metrics import metrics
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.search_provider import search as run_search
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse, OutputFormat
from pawgrab.models.scrape import PageMetadata, ScrapeResponse
from pawgrab.models.search import SearchRequest, SearchResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Search"])
_SEARCH_CONCURRENCY = 5


def _host_matches_domain(host: str, domain: str) -> bool:
    host = (host or "").lower().removeprefix("www.")
    domain = domain.lower().removeprefix("www.")
    return host == domain or host.endswith(f".{domain}")


def _filter_domains(items: list[dict], include: list[str] | None, exclude: list[str] | None) -> list[dict]:
    if not include and not exclude:
        return items
    kept = []
    for item in items:
        host = urlparse(item.get("link", "")).hostname or ""
        if exclude and any(_host_matches_domain(host, d) for d in exclude):
            continue
        if include and not any(_host_matches_domain(host, d) for d in include):
            continue
        kept.append(item)
    return kept


@router.post(
    "/search",
    response_model=SearchResponse,
    responses={
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        502: {"model": ErrorResponse, "description": "Search provider error"},
    },
)
async def search(req: SearchRequest):
    """Search the web with the configured provider and scrape each result page in parallel.

    Set scrape=false to get only the search results.
    """
    try:
        serp = await run_search(
            req.query,
            num_results=req.num_results,
            page=req.page,
            time_range=req.time_range,
            safesearch=req.safesearch,
            region=req.region,
            category=req.category,
        )
    except Exception as exc:
        logger.error("search_failed", query=req.query, error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.SEARCH_FAILED,
            message=f"Search provider error: {type(exc).__name__}",
        ) from exc
    metrics.search_total.inc()
    serp_items = _filter_domains(serp["results"], req.include_domains, req.exclude_domains)
    urls = [r["link"] for r in serp_items]

    serp_fields = {
        "search_results": serp_items,
        "answers": serp["answers"],
        "infoboxes": serp["infoboxes"],
        "suggestions": serp["suggestions"],
        "corrections": serp["corrections"],
        "unresponsive_engines": serp["unresponsive_engines"],
        "served_by": serp.get("served_by", []),
        "timings": serp["timings"],
        "page": serp["page"],
    }

    if not req.scrape or not urls:
        return SearchResponse(success=True, query=req.query, results=[], total=0, **serp_fields)
    pool, proxy_pool = await try_browser_pool(), await try_proxy_pool()
    use_index = req.prefer_index and req.formats == [OutputFormat.MARKDOWN]
    sem = asyncio.Semaphore(_SEARCH_CONCURRENCY)

    async def _scrape_one(url: str) -> ScrapeResponse | None:
        async with sem:
            if use_index:
                try:
                    cached = await content_index.get(url)
                    if cached and cached.get("markdown"):
                        metrics.index_hits.inc()
                        meta = (
                            PageMetadata(title=cached.get("title") or None, url=url, status_code=200, word_count=int(cached.get("word_count") or 0))
                            if req.include_metadata
                            else None
                        )
                        resp = ScrapeResponse(success=True, url=url, markdown=cached["markdown"], metadata=meta)
                        resp.warnings.append("served from content index (no live fetch)")
                        return resp
                except Exception as exc:
                    logger.debug("index_lookup_failed", url=url, error=str(exc))
            try:
                return await scrape_url(
                    url,
                    formats=req.formats,
                    include_metadata=req.include_metadata,
                    browser_pool=pool,
                    proxy_pool=proxy_pool,
                )
            except Exception as exc:
                logger.warning("search_scrape_failed", url=url, error=str(exc))
                return None

    outcomes = await asyncio.gather(*[_scrape_one(u) for u in urls])
    results = [response for response in outcomes if response is not None]
    return SearchResponse(
        success=len(results) > 0,
        query=req.query,
        results=results,
        total=len(results),
        failed_urls=[url for url, response in zip(urls, outcomes, strict=True) if response is None],
        **serp_fields,
    )
