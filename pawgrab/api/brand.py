import asyncio
import base64
import time
from typing import Literal

import structlog
from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from pawgrab.api.errors import fetch_errors
from pawgrab.config import settings
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine import access
from pawgrab.engine.brand import build_brand, find_logo, read_styleguide
from pawgrab.engine.cache import get_cached, is_shareable, set_cached
from pawgrab.engine.site_profile import homepage_urls
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.brand import BrandRequest, BrandResponse, StyleguideRequest, StyleguideResponse, normalize_domain
from pawgrab.models.common import ErrorResponse
from pawgrab.utils.url_safety import assert_allowed_target

logger = structlog.get_logger()
router = APIRouter(tags=["Brand"])
_LOGO_TIMEOUT_MS = 60_000
_MAX_CACHED_LOGO_BYTES = 1024 * 1024
_PARTIAL_TTL_S = 3600
_ERRORS = {
    400: {"model": ErrorResponse, "description": "The address is private or internal"},
    403: {"model": ErrorResponse, "description": "Blocked by robots.txt"},
    502: {"model": ErrorResponse, "description": "The site could not be read"},
    504: {"model": ErrorResponse, "description": "Request timed out"},
}
_IMAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "cross-origin",
}


async def _within(timeout_ms: int, build, urls: list[str], **options):
    """Run one of the site readers with the shared pools, turning its failures into API errors."""
    deadline = time.monotonic() + timeout_ms / 1000
    with fetch_errors("brand_failed", timeout_ms, url=urls[0]):
        async with asyncio.timeout(timeout_ms / 1000):
            pool, proxies = await try_browser_pool(), await try_proxy_pool()
            return await build(urls, deadline=deadline, browser_pool=pool, proxy_pool=proxies, **options)


async def _cached(kind: str, model: type[BaseModel], req: StyleguideRequest, domain: str | None, build, **options) -> BaseModel:
    """Serve a stored answer for the same target, or build and store a new one."""
    urls = [str(req.url)] if req.url else homepage_urls(domain)
    ttl = settings.brand_cache_ttl if req.cache_ttl is None else req.cache_ttl
    usable = ttl > 0 and is_shareable(url=urls[0])
    assert_allowed_target(urls[0])
    params = {"kind": kind, "target": "page" if req.url else "domain", "domain_limits": access.domain_limits()}
    if usable and (stored := await get_cached(urls[0], params)):
        try:
            return model.model_validate({**stored, "cache_hit": True})
        except ValueError:
            logger.warning("cache_entry_invalid", url=urls[0])
    response = await _within(req.timeout, build, urls, **options)
    if usable:
        await set_cached(urls[0], params, response.model_dump(mode="json"), min(ttl, _PARTIAL_TTL_S) if response.warnings else ttl)
    return response


@router.post("/brand", response_model=BrandResponse, responses=_ERRORS)
async def brand(req: BrandRequest):
    """Read a brand's name, logos, colors, fonts, social profiles and contact details from its website, found by domain, page URL or work email.
    Each value comes with its source and a confidence.
    """
    domain = req.email.rpartition("@")[2] if req.email else req.domain
    return await _cached("brand", BrandResponse, req, domain, build_brand, whole_site=req.url is None)


@router.post("/styleguide", response_model=StyleguideResponse, responses=_ERRORS)
async def styleguide(req: StyleguideRequest):
    """Measure a page's typography, colors, spacing, radii, shadows, fonts and component styles in a browser, or read them from its stylesheets when no browser is available."""
    return await _cached("styleguide", StyleguideResponse, req, req.domain, read_styleguide)


@router.get(
    "/logo/{domain}",
    response_class=Response,
    responses={**_ERRORS, 200: {"content": {"image/*": {}}}, 404: {"model": ErrorResponse, "description": "The site has no usable logo"}},
)
async def logo(
    domain: str,
    type: Literal["logo", "icon"] | None = Query(default=None, description="Only the site's logo, or only its icon; the best of both when left out"),
    background: Literal["light", "dark"] = Query(default="light", description="Background the image will be shown on"),
):
    """Return the image that best represents a domain.
    SVG files are rebuilt without scripts, event handlers or outside references.
    The X-Logo headers tell where it was found and which background it suits.
    """
    try:
        domain = normalize_domain(domain)
    except ValueError as exc:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, "Invalid domain", str(exc)) from None
    urls, params = homepage_urls(domain), {"kind": "logo", "type": type, "background": background, "domain_limits": access.domain_limits()}
    assert_allowed_target(urls[0])
    found = await get_cached(urls[0], params) if settings.brand_cache_ttl > 0 else None
    if not found:
        best, complete = await _within(_LOGO_TIMEOUT_MS, find_logo, urls, kind=type, background=background)
        if best is None:
            raise PawgrabError.not_found(domain, "Logo")
        found = {"data": base64.b64encode(best.image.data).decode(), "mime": best.image.mime, **best.info.model_dump(include={"type", "source", "background"})}
        if len(best.image.data) <= _MAX_CACHED_LOGO_BYTES:
            await set_cached(urls[0], params, found, settings.brand_cache_ttl if complete else min(settings.brand_cache_ttl, _PARTIAL_TTL_S))
    headers = {**_IMAGE_HEADERS, "X-Logo-Type": found["type"], "X-Logo-Source": found["source"], "X-Logo-Background": found["background"] or "unknown"}
    return Response(content=base64.b64decode(found["data"]), media_type=found["mime"], headers=headers)
