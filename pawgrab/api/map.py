import asyncio

import structlog
from fastapi import APIRouter

from pawgrab.engine.index import summaries
from pawgrab.engine.ranking import rank_urls
from pawgrab.engine.sitemap import MAX_CANDIDATES, discover_urls
from pawgrab.engine.url_filter import PathFilter, SlowPatternError
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.map import MapLink, MapRequest, MapResponse
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
router = APIRouter(tags=["Map"])


async def _links(urls: list[str], details: dict[str, dict[str, str]]) -> list[MapLink]:
    """What the site and the content index say about each URL."""
    indexed = await summaries(urls)
    links = []
    for url in urls:
        known, stored = details.get(url, {}), indexed.get(url, {})
        title, description = (stored.get(field) or known.get(field) or None for field in ("title", "description"))
        links.append(MapLink(url=url, title=title, description=description, lastmod=known.get("lastmod")))
    return links


def _without_queries(urls: list[str], details: dict[str, dict[str, str]]) -> list[str]:
    """Each path once, keeping the details of the first URL that had them."""
    paths = {}
    for url in urls:
        path = url.split("#")[0].split("?")[0]
        paths[path] = None
        if path != url and url in details:
            details.setdefault(path, details[url])
    return list(paths)


@router.post(
    "/map",
    response_model=MapResponse,
    responses={
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        502: {"model": ErrorResponse, "description": "Failed to discover URLs"},
    },
)
async def map_site(req: MapRequest):
    """Discover the URLs of a site from its sitemap, robots.txt or page links, and report which method was used."""
    url = str(req.url)
    details: dict[str, dict[str, str]] = {}
    patterns = PathFilter(req.include_path_patterns, req.exclude_path_patterns)

    try:
        urls, source = await discover_urls(
            url,
            include_subdomains=req.include_subdomains,
            limit=MAX_CANDIDATES if req.search or req.ignore_query_parameters else req.limit,
            sitemap=req.sitemap,
            accept=patterns.accept if req.include_path_patterns or req.exclude_path_patterns else None,
            details=details if req.include_metadata or req.search else None,
        )
        if req.ignore_query_parameters:
            urls = _without_queries(urls, details)
        scores: list[float] | None = None
        if req.search:
            titles = [details.get(u, {}).get("title", "") for u in urls]
            ranked = (await asyncio.to_thread(rank_urls, req.search, urls, titles))[: req.limit]
            urls = [u for u, _ in ranked]
            scores = [round(s, 4) for _, s in ranked]
        urls = urls[: req.limit]
        return MapResponse(
            success=True,
            url=url,
            urls=urls,
            scores=scores,
            links=await _links(urls, details) if req.include_metadata else None,
            total=len(urls),
            source=source,
        )
    except SSRFError:
        raise PawgrabError.private_url() from None
    except SlowPatternError as exc:
        raise PawgrabError(status_code=422, code=ErrorCode.VALIDATION_ERROR, message=str(exc)) from exc
    except Exception as exc:
        logger.error("map_failed", url=url, error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.FETCH_FAILED,
            message=f"Failed to discover URLs: {type(exc).__name__}",
        ) from exc
