import asyncio

import structlog
from fastapi import APIRouter

from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine import index as content_index
from pawgrab.engine.highlights import best_passages
from pawgrab.engine.metrics import metrics
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.search_provider import search as run_search
from pawgrab.engine.verticals import SearchScope, multi_web_search, vertical_search
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse, OutputFormat
from pawgrab.models.scrape import PageMetadata, ScrapeResponse
from pawgrab.models.search import SearchRequest, SearchResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Search"])
_SEARCH_CONCURRENCY = 5


def _scope(req: SearchRequest) -> SearchScope:
    return SearchScope(
        num_results=req.num_results,
        page=req.page,
        region=req.region,
        time_range=req.time_range,
        safesearch=req.safesearch,
        category=req.category,
        from_date=req.from_date and req.from_date.isoformat(),
        to_date=req.to_date and req.to_date.isoformat(),
        sort=req.sort,
        include=req.include_domains,
        exclude=req.exclude_domains,
        kinds=req.developer_types,
        web=run_search,
    )


async def _run(req: SearchRequest) -> dict:
    """The search results of every query on the requested vertical."""
    queries = list(dict.fromkeys([req.query, *req.queries]))
    scope = _scope(req)
    if req.vertical != "web":
        return await vertical_search(req.vertical, queries, scope)
    return await (multi_web_search(queries, scope) if len(queries) > 1 else scope.web_search(req.query))


def _add_highlights(req: SearchRequest, items: list[dict], pages: list[ScrapeResponse | None]) -> None:
    """Put the best passages of each page on its search result."""
    query = " ".join([req.query, *req.queries])
    for item, page in zip(items, pages, strict=True):
        text = (page.text or page.markdown or "") if page and page.success else ""
        item["highlights"] = [passage for passage, _ in best_passages(query, text, req.highlight_chars)]
        if page and OutputFormat.TEXT not in req.formats:
            page.text = None


@router.post(
    "/search",
    response_model=SearchResponse,
    responses={
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        502: {"model": ErrorResponse, "description": "Search provider error"},
    },
)
async def search(req: SearchRequest):
    """Search the web, news, papers, developer sources or government sites and scrape each result page in parallel.

    Set scrape=false to get only the search results, and highlights=true for the passages that match the query best.
    """
    try:
        serp = await _run(req)
    except Exception as exc:
        logger.error("search_failed", query=req.query, error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.SEARCH_FAILED,
            message=f"Search provider error: {type(exc).__name__}",
        ) from exc
    metrics.search_total.inc()
    serp_items = serp["results"]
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

    if not (req.scrape or req.highlights) or not urls:
        return SearchResponse(success=True, query=req.query, results=[], total=0, **serp_fields)
    pool, proxy_pool = await try_browser_pool(), await try_proxy_pool()
    use_index = req.prefer_index and req.formats == [OutputFormat.MARKDOWN]
    formats = list(dict.fromkeys([*req.formats, OutputFormat.TEXT])) if req.highlights else req.formats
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
                    formats=formats,
                    include_metadata=req.include_metadata,
                    browser_pool=pool,
                    proxy_pool=proxy_pool,
                )
            except Exception as exc:
                logger.warning("search_scrape_failed", url=url, error=str(exc))
                return None

    outcomes = await asyncio.gather(*[_scrape_one(u) for u in urls])
    if req.highlights:
        await asyncio.to_thread(_add_highlights, req, serp_items, outcomes)
    if not req.scrape:
        outcomes, urls = [], []
    results = [response for response in outcomes if response is not None]
    return SearchResponse(
        success=len(results) > 0 or not req.scrape,
        query=req.query,
        results=results,
        total=len(results),
        failed_urls=[url for url, response in zip(urls, outcomes, strict=True) if response is None],
        **serp_fields,
    )
