from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import structlog
from lxml import html as lxml_html

from pawgrab.engine.assets import fetch_asset
from pawgrab.engine.css import StyleSheets, media_applies
from pawgrab.engine.fetcher import FetchResult, fetch_page
from pawgrab.engine.links import absolute_url, page_base
from pawgrab.engine.measure import MEASURE_JS
from pawgrab.engine.styleguide import Facts, read_measured, read_stylesheets, root_variables
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.text import make_soup, parse_document
from pawgrab.utils.url_safety import site_of

logger = structlog.get_logger()
_MAX_SHEETS = 20
_MAX_SHEET_BYTES = 2 * 1024 * 1024
_MAX_CSS_CHARS = 5 * 1024 * 1024
_MAX_HTML_CHARS = 8 * 1024 * 1024
_SHEETS_BUDGET_S = 15.0
_RESERVE_S = 2.0
_BROWSER_SHARE = 0.7
_MAX_DEPTH = 256
_SHARED_HOSTS = frozenset(
    """github.io gitlab.io pages.dev workers.dev vercel.app now.sh netlify.app netlify.com herokuapp.com onrender.com railway.app fly.dev deno.dev surge.sh glitch.me
    replit.app repl.co web.app firebaseapp.com appspot.com run.app azurewebsites.net azurestaticapps.net windows.net amazonaws.com cloudfront.net amplifyapp.com
    ngrok.io ngrok.app myshopify.com bigcartel.com gumroad.com blogspot.com blogspot.co.uk blogspot.com.br blogspot.de blogspot.fr wordpress.com wixsite.com
    weebly.com squarespace.com webflow.io framer.app framer.website framer.ai carrd.co strikingly.com jimdofree.com jimdosite.com godaddysites.com substack.com
    medium.com tumblr.com ghost.io notion.site readthedocs.io gitbook.io hubspotpagebuilder.com lovable.app bubbleapps.io streamlit.app hf.space eu.org me.uk
    ltd.uk plc.uk""".split()
)


@dataclass(slots=True)
class Site:
    url: str
    html: str
    tree: Any
    base: str
    facts: Facts | None = None
    sheets: StyleSheets = field(default_factory=StyleSheets)
    headers: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").removeprefix("www.")

    def is_own(self, url: str) -> bool:
        """Whether an address belongs to this site, subdomains included."""
        try:
            return owner_of(urlsplit(url).hostname or "") == owner_of(self.host)
        except ValueError:
            return False


def owner_of(host: str) -> str:
    """The domain its owner registered; on a hosting provider's shared domain, the whole host."""
    parent = site_of(host)
    return host.lower().rstrip(".").removeprefix("www.") if parent in _SHARED_HOSTS else parent


def time_left(deadline: float) -> float:
    return deadline - time.monotonic()


def homepage_urls(domain: str) -> list[str]:
    """Addresses to try for a domain, most likely first."""
    parent = owner_of(domain)
    urls = [f"https://{domain}/"]
    if not domain.startswith("www."):
        urls.append(f"https://www.{domain}/")
    if parent not in (domain, domain.removeprefix("www.")):
        urls.append(f"https://{parent}/")
    return [*urls, f"http://{domain}/"]


def _check_page(result: FetchResult) -> None:
    """Refuse block pages, errors and files, whose looks say nothing about the site."""
    if result.challenge and result.challenge.detected:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"Blocked by the site's bot protection (HTTP {result.status_code})")
    if not 200 <= result.status_code < 400:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, f"The site answered with HTTP {result.status_code}")
    kind = result.header("content-type") or "text/html"
    if result.content_bytes is not None or "<" not in result.html or "html" not in kind.lower():
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, "The address is not a web page")


async def _fetch(url: str, deadline: float, browser_pool, proxy_pool) -> FetchResult:
    """Load a page in the browser, or over plain HTTP when that is missing or fails."""
    await guard_url(url)
    if browser_pool is not None:
        budget = time_left(deadline) * _BROWSER_SHARE
        try:
            load = fetch_page(url, wait_for_js=True, timeout=int(budget * 1000), browser_pool=browser_pool, proxy_pool=proxy_pool, measure_script=MEASURE_JS)
            result = await asyncio.wait_for(load, budget + 1)
            _check_page(result)
            return result
        except PermissionError:
            raise
        except Exception as exc:
            logger.info("site_render_failed", url=url, error=str(exc))
    result = await fetch_page(url, wait_for_js=False, timeout=max(1_000, int((time_left(deadline) - _RESERVE_S) * 1000)), proxy_pool=proxy_pool)
    _check_page(result)
    return result


async def load_site(urls: list[str], *, deadline: float, browser_pool=None, proxy_pool=None) -> Site:
    """Load the first of *urls* that gives a real page, with the facts about its styles.
    @param deadline float - time.monotonic() value by which the caller must be done
    """
    failure: Exception | None = None
    for position, url in enumerate(urls):
        share = time.monotonic() + time_left(deadline) * (1.0 if position == len(urls) - 1 else 0.6)
        try:
            return await _read(await _fetch(url, share, browser_pool, proxy_pool), deadline)
        except PermissionError:
            raise
        except Exception as exc:
            failure = failure or exc
            if isinstance(exc, PawgrabError) and "bot protection" in exc.message:
                break
    raise failure or ValueError("no address to load")


def parse_page(html: str) -> tuple[str, Any, bool]:
    """Parse a page, dropping what is nested deeper than any real layout, which would take minutes to read.
    @return tuple - the HTML kept, its tree, and whether anything was dropped
    """
    tree = parse_document(html)
    level = [tree]
    for _ in range(_MAX_DEPTH):
        level = [child for el in level for child in el]
    deep = [el for el in level if len(el)]
    for el in deep:
        del el[:]
    return (lxml_html.tostring(tree, encoding="unicode") if deep else html), tree, bool(deep)


async def _read(result: FetchResult, deadline: float) -> Site:
    html, tree, cut = await asyncio.to_thread(parse_page, result.html[:_MAX_HTML_CHARS])
    site = Site(result.url, html, tree, page_base(tree, result.url), headers={k.lower(): v for k, v in result.resp_headers.items()})
    if cut:
        site.warnings.append(f"Elements nested more than {_MAX_DEPTH} levels deep were left out")
    await _load_sheets(site, deadline)
    measured = read_measured(result.measured) if result.used_browser else None
    if measured is None:
        site.warnings.append("No browser measurements: styles were read from stylesheets and may miss what scripts change")
    site.facts = await asyncio.to_thread(_read_facts, site, measured)
    return site


def _read_facts(site: Site, measured: Facts | None) -> Facts:
    facts = measured or read_stylesheets(site.html, site.sheets)
    facts.variables = root_variables(make_soup("<html" + _root_attributes(site.tree) + "></html>").html, site.sheets)
    return facts


def _root_attributes(tree) -> str:
    """The root tag's class, theme and language, which decide the variables that apply to it."""
    kept = [(k, v) for k, v in tree.attrib.items() if (k in ("class", "lang", "id") or k.startswith("data-")) and len(v) < 2_000 and '"' not in v]
    return "".join(f' {k}="{v}"' for k, v in kept)


async def _load_sheets(site: Site, deadline: float) -> None:
    """Read the page's stylesheets in document order, skipping those that fail or are too large."""
    entries: list[tuple[str, str]] = []
    for el in site.tree.iter("style", "link"):
        if el.tag == "style" and el.text and media_applies(el.get("media") or "all"):
            entries.append(("", el.text))
        elif el.tag == "link" and _is_loaded_sheet(el):
            entries.append((absolute_url(el.get("href"), site.base), ""))
    linked = list(dict.fromkeys(url for url, _ in entries if url))[:_MAX_SHEETS]
    budget = min(_SHEETS_BUDGET_S, (time_left(deadline) - _RESERVE_S) * 0.6)
    texts = await _fetch_sheets(site, linked, budget)
    imported: list[str] = []
    room = _MAX_CSS_CHARS
    for url, inline in entries:
        text = texts.get(url, "") if url else inline
        if text and len(text) <= room:
            room -= len(text)
            imported += await asyncio.to_thread(site.sheets.add, text, url or site.base)
    extra = [url for url in dict.fromkeys(imported) if url not in texts][: _MAX_SHEETS - len(linked)]
    for url, text in (await _fetch_sheets(site, extra, min(budget, 5.0))).items():
        if len(text) <= room:
            room -= len(text)
            await asyncio.to_thread(site.sheets.add, text, url)


def _is_loaded_sheet(link) -> bool:
    rel = (link.get("rel") or "").lower().split()
    media = link.get("media") or "all"
    return "stylesheet" in rel and "alternate" not in rel and bool(link.get("href")) and (media_applies(media) or "media" in (link.get("onload") or ""))


async def _fetch_sheets(site: Site, urls: list[str], budget: float) -> dict[str, str]:
    if not urls or budget <= 0:
        return {}

    async def _one(url: str) -> str:
        return (await fetch_asset(url, limit=_MAX_SHEET_BYTES, accept="text/css,*/*;q=0.1", referer=site.url)).decode("utf-8", "replace")

    results = await gather_within([_one(url) for url in urls], budget)
    failed = sum(1 for r in results if r is None)
    if failed:
        site.warnings.append(f"{failed} of {len(urls)} stylesheets could not be read")
    return {url: text for url, text in zip(urls, results, strict=True) if text is not None}


async def gather_within(coroutines: list, budget: float, *, limit: int = 6) -> list:
    """Results in order, with None for each that failed or ran past *budget* seconds."""
    slots = asyncio.Semaphore(limit)

    async def _run(coroutine):
        try:
            async with slots:
                return await coroutine
        finally:
            coroutine.close()

    tasks = [asyncio.create_task(_run(c)) for c in coroutines]
    if not tasks:
        return []
    try:
        await asyncio.wait(tasks, timeout=max(budget, 0))
    finally:
        for task in tasks:
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return [None if task.cancelled() or task.exception() is not None else task.result() for task in tasks]
