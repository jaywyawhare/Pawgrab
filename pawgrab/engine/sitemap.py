from __future__ import annotations

import asyncio
import gzip
import io
import time
from urllib.parse import urljoin, urlparse

import structlog
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from pawgrab.config import settings
from pawgrab.engine.robots import crawl_hints
from pawgrab.utils.url import get_base_url
from pawgrab.utils.url_safety import assert_public_url, get_public
from pawgrab.utils.xmlsafe import safe_fromstring

logger = structlog.get_logger()
_SITEMAP_PATHS = ["/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"]
_MAX_SITEMAP_DEPTH = 3
_MAX_SITEMAPS = 200
_SITEMAP_CONCURRENCY = 5
_MAX_SITEMAP_BYTES = 50 * 1024 * 1024
_DISCOVERY_BUDGET_S = 60.0


def _session() -> AsyncSession:
    return AsyncSession(curl_options={CurlOpt.MAXFILESIZE_LARGE: _MAX_SITEMAP_BYTES})


async def discover_urls(
    url: str,
    *,
    include_subdomains: bool = False,
    limit: int = 5000,
) -> tuple[list[str], str]:
    """Find a site's URLs in its sitemaps, or else in the links of its homepage.
    @return tuple - the URLs, and sitemap or crawl for where they came from
    """
    deadline = time.monotonic() + _DISCOVERY_BUDGET_S
    await assert_public_url(url)
    base = get_base_url(url)
    domain = _host(url)
    seen: set[str] = set()
    try:
        _, declared = await crawl_hints(url)
    except Exception:
        declared = []
    if declared:
        found = await _fetch_all(declared, limit=limit, depth=0, seen=seen, deadline=deadline)
        urls = _scoped(found, domain, include_subdomains)
        if urls:
            return urls[:limit], "sitemap"
    for path in _SITEMAP_PATHS:
        urls = _scoped(await _fetch_sitemap(base + path, limit=limit, seen=seen, deadline=deadline), domain, include_subdomains)
        if urls:
            return urls[:limit], "sitemap"
    urls = await _extract_homepage_links(url, include_subdomains=include_subdomains)
    return urls[:limit], "crawl"


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _in_scope(host: str, domain: str, include_subdomains: bool) -> bool:
    """Whether a host belongs to the site; ``www`` and the bare name are the same site."""
    host, domain = host.removeprefix("www."), domain.removeprefix("www.")
    return host == domain or (include_subdomains and host.endswith("." + domain))


def _scoped(urls: list[str], domain: str, include_subdomains: bool) -> list[str]:
    return [u for u in dict.fromkeys(urls) if u.startswith(("http://", "https://")) and _in_scope(_host(u), domain, include_subdomains)]


async def _fetch_all(sitemaps: list[str], *, limit: int, depth: int, seen: set[str], deadline: float) -> list[str]:
    """Fetch sitemaps a few at a time, in order, until *limit* page URLs are collected."""
    pages: list[str] = []
    for i in range(0, len(sitemaps), _SITEMAP_CONCURRENCY):
        if len(pages) >= limit:
            break
        batch = [_fetch_sitemap(u, limit=limit, depth=depth, seen=seen, deadline=deadline) for u in sitemaps[i : i + _SITEMAP_CONCURRENCY]]
        for found in await asyncio.gather(*batch):
            pages.extend(found)
    return pages[:limit]


def _body_text(resp) -> str:
    """Sitemap text, decompressing ``.xml.gz`` files served as plain downloads."""
    content = getattr(resp, "content", None)
    if isinstance(content, bytes) and content[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as f:
            return f.read(_MAX_SITEMAP_BYTES).decode("utf-8", errors="replace")
    return resp.text


async def _fetch_sitemap(
    url: str,
    *,
    limit: int = 5000,
    depth: int = 0,
    seen: set[str] | None = None,
    deadline: float = float("inf"),
) -> list[str]:
    """Page URLs of a sitemap, following sitemap indexes down to their children.
    @param seen set[str] - sitemaps already fetched
    @param deadline float - monotonic time after which nothing new is fetched
    """
    seen = seen if seen is not None else set()
    if time.monotonic() > deadline or url in seen or depth > _MAX_SITEMAP_DEPTH or len(seen) >= _MAX_SITEMAPS:
        return []
    seen.add(url)
    try:
        async with _session() as session:
            resp = await get_public(session, url, timeout=settings.sitemap_fetch_timeout)
        if resp.status_code != 200:
            return []
        kind, locs = _parse_sitemap(_body_text(resp))
    except Exception as exc:
        logger.info("sitemap_fetch_failed", url=url, error=str(exc))
        return []
    if kind != "index":
        return locs[:limit]
    return await _fetch_all(locs, limit=limit, depth=depth + 1, seen=seen, deadline=deadline)


def _parse_sitemap(xml_text: str) -> tuple[str, list[str]]:
    """Parse sitemap XML.
    @return tuple - index or urlset, and the URLs it lists
    """
    try:
        root = safe_fromstring(xml_text)
    except Exception:
        return "urlset", []
    ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""

    def locs(entry: str) -> list[str]:
        found = (el.find(f"{ns}loc") for el in root.findall(f"{ns}{entry}"))
        return [loc.text.strip() for loc in found if loc is not None and loc.text]

    children = locs("sitemap")
    return ("index", children) if children else ("urlset", locs("url"))


async def _extract_homepage_links(
    url: str,
    *,
    include_subdomains: bool = False,
) -> list[str]:
    """Links on the homepage that stay on the site."""
    try:
        async with _session() as session:
            resp = await get_public(session, url, timeout=settings.sitemap_fetch_timeout)
        if resp.status_code != 200:
            return []
    except Exception:
        return []
    try:
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return []
    domain = _host(url)
    base_tag = soup.find("base", href=True)
    page_url = urljoin(url, base_tag["href"]) if base_tag else url
    seen: set[str] = set()
    urls: list[str] = []
    for a_tag in soup.find_all("a", href=True):
        try:
            parsed = urlparse(urljoin(page_url, a_tag["href"].strip()))
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not _in_scope((parsed.hostname or "").lower(), domain, include_subdomains):
            continue
        normalized = parsed._replace(path=parsed.path.rstrip("/") or "/", params="", fragment="").geturl()
        if normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)
    return urls
