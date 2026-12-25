from __future__ import annotations

import asyncio
import gzip
import io
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import structlog
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from pawgrab.config import settings
from pawgrab.engine.robots import crawl_hints
from pawgrab.engine.url_filter import SlowPatternError
from pawgrab.utils.url import MAX_URL_CHARS, get_base_url
from pawgrab.utils.url_safety import assert_public_url, get_public
from pawgrab.utils.xmlsafe import safe_fromstring

logger = structlog.get_logger()
_SITEMAP_PATHS = ["/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"]
_MAX_SITEMAP_DEPTH = 3
_MAX_SITEMAPS = 200
_SITEMAP_CONCURRENCY = 5
_MAX_SITEMAP_BYTES = 50 * 1024 * 1024
_DISCOVERY_BUDGET_S = 60.0
_FILTER_BUDGET_S = 20.0
MAX_CANDIDATES = 50_000


async def _get(url: str):
    async with AsyncSession(curl_options={CurlOpt.MAXFILESIZE_LARGE: _MAX_SITEMAP_BYTES}) as session:
        return await get_public(session, url, timeout=settings.sitemap_fetch_timeout)


async def discover_urls(
    url: str,
    *,
    include_subdomains: bool = False,
    limit: int = 5000,
    sitemap: str | None = None,
    accept: Callable[[str], bool] | None = None,
    details: dict[str, dict[str, str]] | None = None,
) -> tuple[list[str], str]:
    """Find a site's URLs in its sitemaps, or else in the links of its homepage.
    @param sitemap str - include for both sources, skip for links only, only for sitemaps only
    @param accept callable - which URLs to keep, checked before the limit applies
    @param details dict - filled with the title, description and lastmod known for each URL
    @return tuple - the URLs, and sitemap or crawl for where they came from
    """
    if sitemap == "skip":
        await assert_public_url(url)
        return await _homepage_urls(url, include_subdomains, limit, accept, details), "crawl"
    urls = await _sitemap_urls(url, include_subdomains, limit, accept, details)
    if sitemap == "only" or (urls and sitemap != "include"):
        return urls, "sitemap"
    links = await _homepage_urls(url, include_subdomains, limit, accept, details)
    merged = list(dict.fromkeys(_as_listed(links, urls, details) + urls))[:limit]
    return merged, "sitemap+crawl" if urls and links else "sitemap" if urls else "crawl"


def _as_listed(links: list[str], listed: list[str], details: dict[str, dict[str, str]] | None) -> list[str]:
    """Spell links as the sitemap does where they differ only in a trailing slash, moving their details along."""
    spelling = {url.rstrip("/"): url for url in listed}
    renamed = [spelling.get(link.rstrip("/"), link) for link in links]
    for link, url in zip(links, renamed, strict=True):
        if details is not None and link != url and link in details:
            details[url] = {**details[link], **details.get(url, {})}
    return renamed


async def _homepage_urls(url: str, include_subdomains: bool, limit: int, accept: Callable[[str], bool] | None, details: dict | None) -> list[str]:
    """Accepted links on the homepage that stay on the site."""
    try:
        resp = await _get(url)
    except Exception:
        return []
    if resp.status_code != 200:
        return []
    urls = await asyncio.to_thread(_page_links, resp.text, url, include_subdomains, details)
    return await asyncio.to_thread(_keep, urls, accept, limit, time.monotonic() + _FILTER_BUDGET_S)


def _keep(urls: list[str], accept: Callable[[str], bool] | None, limit: int, deadline: float) -> list[str]:
    """The first *limit* accepted URLs."""
    if accept is None:
        return urls[:limit]
    kept: list[str] = []
    for url in urls:
        if len(kept) >= limit or time.monotonic() > deadline:
            break
        try:
            if accept(url):
                kept.append(url)
        except SlowPatternError:
            raise
        except ValueError:
            continue
    return kept


async def _sitemap_urls(
    url: str,
    include_subdomains: bool,
    limit: int,
    accept: Callable[[str], bool] | None,
    details: dict | None,
) -> list[str]:
    """Up to *limit* accepted URLs from the site's sitemaps."""
    deadline = time.monotonic() + _DISCOVERY_BUDGET_S
    await assert_public_url(url)
    base = get_base_url(url)
    domain = _host(url)
    seen: set[str] = set()

    def wanted(page: str) -> bool:
        return len(page) <= MAX_URL_CHARS and page.startswith(("http://", "https://")) and _in_scope(_host(page), domain, include_subdomains) and (accept is None or accept(page))

    try:
        _, declared = await crawl_hints(url)
    except Exception:
        declared = []
    if declared:
        urls = await _fetch_all(declared, limit=limit, depth=0, seen=seen, deadline=deadline, details=details, accept=wanted)
        if urls:
            return urls
    for path in _SITEMAP_PATHS:
        urls = await _fetch_sitemap(base + path, limit=limit, seen=seen, deadline=deadline, details=details, accept=wanted)
        if urls:
            return list(dict.fromkeys(urls))
    return []


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _in_scope(host: str, domain: str, include_subdomains: bool) -> bool:
    """Whether a host belongs to the site; ``www`` and the bare name are the same site."""
    host, domain = host.removeprefix("www."), domain.removeprefix("www.")
    return host == domain or (include_subdomains and host.endswith("." + domain))


async def _fetch_all(
    sitemaps: list[str],
    *,
    limit: int,
    depth: int,
    seen: set[str],
    deadline: float,
    details: dict | None,
    accept: Callable[[str], bool],
) -> list[str]:
    """Fetch sitemaps a few at a time, in order, until *limit* page URLs are collected."""
    pages: dict[str, None] = {}
    options = {"limit": limit, "depth": depth, "seen": seen, "deadline": deadline, "details": details, "accept": accept}
    for i in range(0, len(sitemaps), _SITEMAP_CONCURRENCY):
        if len(pages) >= limit:
            break
        for found in await asyncio.gather(*[_fetch_sitemap(u, **options) for u in sitemaps[i : i + _SITEMAP_CONCURRENCY]]):
            pages.update(dict.fromkeys(found))
    return list(pages)[:limit]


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
    limit: int,
    depth: int = 0,
    seen: set[str],
    deadline: float,
    details: dict | None,
    accept: Callable[[str], bool],
) -> list[str]:
    """Page URLs of a sitemap, following sitemap indexes down to their children.
    @param seen set[str] - sitemaps already fetched
    @param deadline float - monotonic time after which nothing new is fetched
    """
    if time.monotonic() > deadline or url in seen or depth > _MAX_SITEMAP_DEPTH or len(seen) >= _MAX_SITEMAPS:
        return []
    seen.add(url)
    try:
        resp = await _get(url)
        if resp.status_code != 200:
            return []
        kind, locs = await asyncio.to_thread(lambda: _parse_sitemap(_body_text(resp), details))
    except Exception as exc:
        logger.info("sitemap_fetch_failed", url=url, error=str(exc))
        return []
    if kind != "index":
        return await asyncio.to_thread(_keep, locs, accept, limit, deadline)
    return await _fetch_all(locs, limit=limit, depth=depth + 1, seen=seen, deadline=deadline, details=details, accept=accept)


def _entry_details(entry) -> dict[str, str]:
    """The lastmod and news title of a sitemap entry."""
    found = {}
    for el in entry.iter():
        name = el.tag.rpartition("}") if isinstance(el.tag, str) else ("", "", "")
        text = (el.text or "").strip()
        if text and name[2] == "lastmod":
            found["lastmod"] = text[:40]
        elif text and name[2] == "title" and "news" in name[0]:
            found["title"] = text[:300]
    return found


def _parse_sitemap(xml_text: str, details: dict | None = None) -> tuple[str, list[str]]:
    """Parse sitemap XML.
    @param details dict - filled with what the sitemap says about each page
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
    if details is not None and not children:
        for entry in root.findall(f"{ns}url"):
            loc = entry.find(f"{ns}loc")
            if loc is not None and loc.text and len(details) < MAX_CANDIDATES and (known := _entry_details(entry)):
                details.setdefault(loc.text.strip(), {}).update(known)
    return ("index", children) if children else ("urlset", locs("url"))


def _page_links(html: str, url: str, include_subdomains: bool, details: dict | None) -> list[str]:
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    domain = _host(url)
    base_tag = soup.find("base", href=True)
    page_url = urljoin(url, base_tag["href"]) if base_tag and len(base_tag["href"]) <= MAX_URL_CHARS else url
    seen: set[str] = set()
    urls: list[str] = []
    if details is not None:
        meta = soup.find("meta", attrs={"name": "description"})
        described = {"title": soup.title.get_text(" ", strip=True)[:300] if soup.title else "", "description": (meta.get("content") or "").strip()[:500] if meta else ""}
        details.setdefault(url, {}).update({k: v for k, v in described.items() if v})
    for a_tag in soup.find_all("a", href=True):
        if len(a_tag["href"]) > MAX_URL_CHARS:
            continue
        try:
            parsed = urlparse(urljoin(page_url, a_tag["href"].strip()))
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not _in_scope((parsed.hostname or "").lower(), domain, include_subdomains):
            continue
        normalized = parsed._replace(path=parsed.path.rstrip("/") or "/", params="", fragment="").geturl()
        if normalized not in seen and len(normalized) <= MAX_URL_CHARS:
            seen.add(normalized)
            urls.append(normalized)
            if details is not None and (label := a_tag.get_text(" ", strip=True)[:300]):
                details.setdefault(normalized, {}).setdefault("title", label)
    return urls
