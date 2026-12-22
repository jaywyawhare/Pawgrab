import structlog
from fastapi import APIRouter

from pawgrab.engine.ranking import rank_urls
from pawgrab.engine.sitemap import discover_urls
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.map import MapRequest, MapResponse
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
router = APIRouter(tags=["Map"])
_MAX_CANDIDATES = 10_000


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

    try:
        urls, source = await discover_urls(
            url,
            include_subdomains=req.include_subdomains,
            limit=_MAX_CANDIDATES if req.search else req.limit,
        )
        scores: list[float] | None = None
        if req.search:
            ranked = rank_urls(req.search, urls)[: req.limit]
            urls = [u for u, _ in ranked]
            scores = [round(s, 4) for _, s in ranked]
        return MapResponse(
            success=True,
            url=url,
            urls=urls,
            scores=scores,
            total=len(urls),
            source=source,
        )
    except SSRFError:
        raise PawgrabError.private_url() from None
    except Exception as exc:
        logger.error("map_failed", url=url, error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.FETCH_FAILED,
            message=f"Failed to discover URLs: {type(exc).__name__}",
        ) from exc
