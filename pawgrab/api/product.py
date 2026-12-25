import asyncio
import time

import structlog
from fastapi import APIRouter

from pawgrab.api.errors import fetch_errors
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.fetcher import FetchResult, fetch_page
from pawgrab.engine.product import read_product, shopify_handle
from pawgrab.engine.product_state import load_json
from pawgrab.engine.scrape_service import _failure_reason
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.product import ProductRequest, ProductResponse
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import visible_text
from pawgrab.utils.url import resolve_url
from pawgrab.utils.url_safety import is_credential_header, shares_credentials

logger = structlog.get_logger()
router = APIRouter(tags=["Product"])
_STOREFRONT_MS = 8_000
_MIN_RENDER_MS = 5_000


async def _storefront_json(page: FetchResult, req: ProductRequest, timeout: int, proxy_pool) -> dict | None:
    """The Shopify storefront's own JSON for a product page in the caller's market, or None when it is not one or refuses."""
    path = shopify_handle(page.html, page.url)
    if not path or timeout < 1_000:
        return None
    url = resolve_url(page.url, f"{path}.js")
    trusted = shares_credentials(str(req.url), url)
    headers = {name: value for name, value in (req.headers or {}).items() if trusted or not is_credential_header(name)}
    cookies = {**((trusted and req.cookies) or {}), **(page.cookies or {})}
    try:
        async with asyncio.timeout(timeout / 1000):
            await guard_url(url)
            answer = await fetch_page(url, wait_for_js=False, timeout=timeout, proxy_pool=proxy_pool, headers=headers or None, cookies=cookies or None)
    except Exception as exc:
        logger.info("storefront_json_failed", url=url, error=str(exc))
        return None
    data = load_json(answer.html) if answer.status_code == 200 else None
    return data if isinstance(data, dict) else None


async def _read(req: ProductRequest) -> ProductResponse:
    """Fetch the page and read its product, rendering it when plain HTML names a product without a price."""
    url, started = str(req.url), time.monotonic()

    def left_ms() -> int:
        return req.timeout - int((time.monotonic() - started) * 1000)

    pool, proxy_pool = await try_browser_pool(), await try_proxy_pool()
    await guard_url(url)
    options = {"browser_pool": pool, "proxy_pool": proxy_pool, "headers": req.headers, "cookies": req.cookies}
    page = await fetch_page(url, wait_for_js=req.wait_for_js, timeout=max(1_000, left_ms()), **options)
    if page.status_code in (404, 410):
        raise PawgrabError.not_found(url, "Page")
    if reason := _failure_reason(page, await asyncio.to_thread(visible_text, page.html)):
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, reason)
    storefront = await _storefront_json(page, req, min(_STOREFRONT_MS, left_ms() - 500), proxy_pool)
    found = await asyncio.to_thread(read_product, page.html, page.url, shopify=storefront)
    named = found["is_product_page"] and found["product"].price is None
    if named and pool is not None and req.wait_for_js is None and not page.used_browser and left_ms() > _MIN_RENDER_MS:
        try:
            page = await fetch_page(url, wait_for_js=True, timeout=left_ms() - 500, **options)
            rendered = await asyncio.to_thread(read_product, page.html, page.url, shopify=storefront)
            if rendered["is_product_page"] and rendered["product"].price is not None:
                found = rendered
        except Exception as exc:
            logger.info("product_render_failed", url=url, error=str(exc))
    if pool is None and req.wait_for_js:
        found["warnings"].insert(0, "Browser pool unavailable: running without JS rendering")
    return ProductResponse(success=True, url=page.url, **found)


@router.post(
    "/product",
    response_model=ProductResponse,
    responses={
        403: {"model": ErrorResponse, "description": "Blocked by robots.txt"},
        404: {"model": ErrorResponse, "description": "The page does not exist"},
        502: {"model": ErrorResponse, "description": "Failed to fetch URL"},
        504: {"model": ErrorResponse, "description": "Request timed out"},
    },
)
async def product(req: ProductRequest):
    """Read a product page's name, price, stock, rating, identifiers, images and variants from its structured data."""
    with fetch_errors("product_failed", req.timeout, url=str(req.url)):
        async with asyncio.timeout(req.timeout / 1000):
            return await _read(req)
