import asyncio
from xml.etree.ElementTree import ParseError

import structlog
from fastapi import APIRouter

from pawgrab.api.errors import fetch_errors
from pawgrab.engine.sites.registry import PARSERS, find_parser
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.sites import SiteInfo, SiteList, SiteRequest, SiteResponse
from pawgrab.utils.url_safety import assert_allowed_target

logger = structlog.get_logger()
router = APIRouter(tags=["Extract"])
_TIMEOUT_MS = 60_000


@router.get("/extract/sites", response_model=SiteList)
async def list_sites():
    """List the sites that have a structured parser, with an example URL for each."""
    return SiteList(success=True, count=len(PARSERS), parsers=[SiteInfo(name=p.name, description=p.description, example=p.example) for p in PARSERS])


@router.post(
    "/extract/site",
    response_model=SiteResponse,
    responses={
        404: {"model": ErrorResponse, "description": "The page does not exist"},
        422: {"model": ErrorResponse, "description": "No parser handles the URL"},
        429: {"model": ErrorResponse, "description": "The site is rate limiting this server"},
        502: {"model": ErrorResponse, "description": "The site failed or changed its format"},
        504: {"model": ErrorResponse, "description": "Request timed out"},
    },
)
async def extract_site(req: SiteRequest):
    """Read a known public page, such as an app, package, question or post, as structured fields."""
    url = str(req.url)
    assert_allowed_target(url)
    if req.parser:
        parser = next((p for p in PARSERS if p.name == req.parser), None)
        if parser is None:
            raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, f"Unknown parser '{req.parser}'", "GET /extract/sites lists the parsers")
        if not parser.accepts(url):
            raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, f"Parser '{req.parser}' does not handle this URL", f"Example: {parser.example}")
    else:
        parser = find_parser(url)
        if parser is None:
            raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, "No parser handles this URL", "GET /extract/sites lists the supported pages; use POST /scrape for others")
    with fetch_errors("site_extract_failed", _TIMEOUT_MS, parser=parser.name, url=url):
        try:
            async with asyncio.timeout(_TIMEOUT_MS / 1000):
                data = await parser.fetch(url, req.limit)
        except ValueError as exc:
            if str(exc).endswith("not found"):
                raise PawgrabError(404, ErrorCode.RESOURCE_NOT_FOUND, str(exc)) from exc
            if "rate limit" in str(exc) or str(exc).endswith("HTTP 429"):
                raise PawgrabError(429, ErrorCode.RATE_LIMITED, str(exc)) from exc
            raise PawgrabError(502, ErrorCode.EXTRACTION_FAILED, str(exc)) from exc
        except (ParseError, KeyError, TypeError, AttributeError, IndexError) as exc:
            logger.error("site_format_changed", parser=parser.name, url=url, error=repr(exc))
            raise PawgrabError(502, ErrorCode.EXTRACTION_FAILED, f"The answer for '{parser.name}' did not have the expected format") from exc
    return SiteResponse(success=True, url=url, parser=parser.name, data=data)
