from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from pawgrab.config import settings

_TIMEOUT = 180.0


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    return headers


async def _request(method: str, path: str, *, json: dict | None = None) -> dict[str, Any]:
    """Call the API, returning an error dict instead of raising; null fields of the body are left out."""
    if json is not None:
        json = {k: v for k, v in json.items() if v is not None}
    url = f"{settings.mcp_api_url.rstrip('/')}{path}"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.request(method, url, json=json, headers=_headers())
    except httpx.HTTPError as exc:
        return {"error": f"request to Pawgrab API failed: {exc}", "code": "api_unreachable"}
    try:
        body = resp.json()
    except ValueError:
        return {"error": f"non-JSON response (HTTP {resp.status_code})", "code": "bad_response"}
    if resp.status_code >= 400 and isinstance(body, dict):
        body.setdefault("error", f"HTTP {resp.status_code}")
    return body


async def scrape(
    url: str,
    formats: list[str] | None = None,
    wait_for_js: bool | None = None,
    timeout: int = 30000,
) -> dict[str, Any]:
    """Scrape a single URL and return clean markdown, html, text, or json."""
    return await _request("POST", "/scrape", json={"url": url, "timeout": timeout, "formats": formats or None, "wait_for_js": wait_for_js})


async def parse(
    html: str,
    formats: list[str] | None = None,
    css_selector: str | None = None,
) -> dict[str, Any]:
    """Convert raw HTML to clean output formats without fetching it."""
    return await _request("POST", "/parse", json={"html": html, "formats": formats or None, "css_selector": css_selector or None})


async def agent(
    prompt: str,
    urls: list[str] | None = None,
    schema: dict[str, Any] | None = None,
    effort: str = "medium",
) -> dict[str, Any]:
    """Run the agentic extractor: navigate pages to satisfy a prompt and optional JSON schema."""
    return await _request("POST", "/agent", json={"prompt": prompt, "effort": effort, "urls": urls or None, "schema": schema or None})


async def index_search(query: str, k: int = 10) -> dict[str, Any]:
    """Search the local index of already-scraped pages without a live fetch."""
    return await _request("POST", "/index/search", json={"query": query, "k": k})


async def search(
    query: str,
    num_results: int = 5,
    exclude_domains: list[str] | None = None,
) -> dict[str, Any]:
    """Search the web and scrape each result."""
    return await _request("POST", "/search", json={"query": query, "num_results": num_results, "exclude_domains": exclude_domains or None})


async def map_site(url: str, limit: int = 100, search: str | None = None) -> dict[str, Any]:
    """Discover URLs for a site via its sitemap or a shallow crawl, optionally ranked by a query."""
    return await _request("POST", "/map", json={"url": url, "limit": limit, "search": search or None})


async def crawl(url: str, max_pages: int = 10, max_depth: int = 2) -> dict[str, Any]:
    """Start an async crawl job; returns a job id to poll with crawl_status."""
    return await _request(
        "POST",
        "/crawl",
        json={"url": url, "max_pages": max_pages, "max_depth": max_depth},
    )


async def crawl_status(job_id: str, page: int = 1, limit: int = 50) -> dict[str, Any]:
    """Get the status of a crawl job and one page of its results; fetch the next page while has_next is true."""
    return await _request("GET", f"/crawl/{quote(job_id, safe='')}?page={page}&limit={limit}")
