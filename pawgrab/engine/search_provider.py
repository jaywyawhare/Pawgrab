from __future__ import annotations

import asyncio
import base64
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

import orjson
import structlog
from bs4 import BeautifulSoup, Tag
from curl_cffi.requests import AsyncSession

from pawgrab.config import settings
from pawgrab.engine.antibot import random_impersonate, stealth_headers

logger = structlog.get_logger()
_SEARCH_TIMEOUT = 15
_RESULTS_PER_PAGE = 10

_ENGINE_WEIGHTS = {
    "duckduckgo": 1.0,
    "bing": 1.0,
    "brave": 1.0,
    "mojeek": 0.8,
    "yahoo": 0.8,
    "startpage": 0.9,
    "google": 1.3,
}

_META_ENGINES = {
    "general": ("duckduckgo", "bing", "mojeek"),
    "news": ("bing",),
    "images": ("bing",),
    "videos": ("bing",),
}

_ENGINE_CATEGORIES = {
    "duckduckgo": {"general"},
    "bing": {"general", "news", "images", "videos"},
    "brave": {"general"},
    "mojeek": {"general"},
    "yahoo": {"general"},
    "startpage": {"general"},
    "google": {"general", "images"},
}
_TIME_RANGES = ("day", "week", "month", "year")
_FALLBACK_ENGINES = ("google", "bing", "brave", "mojeek", "startpage", "yahoo", "duckduckgo")
_FALLBACK_TIMEOUT = 5.0


@dataclass
class SearchParams:
    page: int = 1
    time_range: str | None = None
    safesearch: int = 0
    region: str = "us-en"
    category: str = "general"

    def normalized(self) -> SearchParams:
        return SearchParams(
            page=max(1, int(self.page or 1)),
            time_range=self.time_range if self.time_range in _TIME_RANGES else None,
            safesearch=self.safesearch if self.safesearch in (0, 1, 2) else 0,
            region=self.region or "us-en",
            category=self.category if self.category in _META_ENGINES else "general",
        )


@dataclass
class EngineResult:
    results: list[dict] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)


@dataclass
class SearchResult:
    url: str
    title: str = ""
    content: str = ""
    type: str = "general"
    thumbnail: str = ""
    engines: set[str] = field(default_factory=set)
    positions: list[int] = field(default_factory=list)
    score: float = 0.0


async def _get_soup(url: str, params: dict) -> BeautifulSoup | None:
    """Fetch and parse a results page with browser TLS impersonation, or None on failure."""
    try:
        async with AsyncSession(impersonate=random_impersonate(), timeout=_SEARCH_TIMEOUT) as session:
            resp = await session.get(url, params=params, headers=stealth_headers(), timeout=_SEARCH_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200:
            logger.warning("search_bad_status", url=url, status=resp.status_code)
            return None
        return BeautifulSoup(resp.text, "html.parser")
    except Exception as exc:
        logger.warning("search_fetch_failed", url=url, error=str(exc))
        return None


def _region_to_market(region: str) -> str:
    """Turn a DuckDuckGo region such as us-en into a Bing market such as en-US."""
    parts = (region or "us-en").split("-")
    if len(parts) == 2:
        country, lang = parts
        return f"{lang.lower()}-{country.upper()}"
    return "en-US"


def _r(url: str, title: str, content: str, type_: str = "general", thumbnail: str = "") -> dict:
    return {"url": url, "title": title, "content": content, "type": type_, "thumbnail": thumbnail}


def _text(el: Tag | None) -> str:
    return el.get_text(" ", strip=True) if el else ""


def _http_url(href: str) -> str | None:
    return href if href.startswith("http") else None


def _organic(
    soup: BeautifulSoup,
    rows: str,
    links: tuple[str, ...],
    snippet: str,
    *,
    real_url: Callable[[str], str | None] = _http_url,
    type_: str = "general",
    limit: int | None = None,
) -> list[dict]:
    """Read title, address and snippet from each result row.
    @param links tuple[str, ...] - title link selectors, best first
    @param real_url Callable - unwraps a tracking link, None to skip the row
    """
    out: list[dict] = []
    for row in soup.select(rows):
        link = next(filter(None, map(row.select_one, links)), None)
        url = real_url(link.get("href", "")) if link else None
        if not url:
            continue
        out.append(_r(url, _text(link), _text(row.select_one(snippet)), type_))
        if limit is not None and len(out) >= limit:
            break
    return out


def _ddg_real_url(href: str) -> str | None:
    if not href:
        return None
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        uddg = parse_qs(parsed.query).get("uddg")
        return uddg[0] if uddg and uddg[0].startswith("http") else None
    if "duckduckgo.com" in parsed.netloc and parsed.path == "/y.js":
        return None
    return href if parsed.scheme in ("http", "https") else None


async def _engine_duckduckgo(query: str, num_results: int, params: SearchParams) -> EngineResult:
    q: dict = {"q": query, "kl": params.region}
    if params.safesearch == 2:
        q["kp"] = "1"
    elif params.safesearch == 0:
        q["kp"] = "-1"
    if params.time_range:
        q["df"] = params.time_range[0]
    if params.page > 1:
        q["s"] = (params.page - 1) * _RESULTS_PER_PAGE * 3
    soup = await _get_soup("https://html.duckduckgo.com/html/", q)
    if soup is None:
        return EngineResult()
    results = _organic(soup, "div.result, div.web-result", ("a.result__a",), ".result__snippet", real_url=_ddg_real_url, limit=num_results * 2)
    return EngineResult(results=results)


def _bing_real_url(href: str) -> str | None:
    if not href:
        return None
    parsed = urlparse(href)
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.netloc.endswith("bing.com") and parsed.path.startswith("/ck/"):
        u = parse_qs(parsed.query).get("u")
        if not u:
            return None
        token = u[0][2:] if u[0].startswith("a1") else u[0]
        try:
            padded = token + "=" * (-len(token) % 4)
            target = base64.urlsafe_b64decode(padded).decode("utf-8", "replace")
            return target if target.startswith(("http://", "https://")) else None
        except Exception:
            return None
    return href


_BING_TIME = {"day": 'ex1:"ez1"', "week": 'ex1:"ez2"', "month": 'ex1:"ez3"'}
_BING_ENDPOINT = {
    "general": "https://www.bing.com/search",
    "news": "https://www.bing.com/news/search",
    "images": "https://www.bing.com/images/search",
    "videos": "https://www.bing.com/videos/search",
}


async def _engine_bing(query: str, num_results: int, params: SearchParams) -> EngineResult:
    count = max(1, min(num_results * 2, 50))
    q: dict = {
        "q": query,
        "count": count,
        "first": (params.page - 1) * count + 1,
        "mkt": _region_to_market(params.region),
        "adlt": {0: "off", 1: "moderate", 2: "strict"}[params.safesearch],
    }
    if params.time_range in _BING_TIME:
        q["filters"] = _BING_TIME[params.time_range]
    elif params.time_range == "year":
        today = int(time.time() // 86_400)
        q["filters"] = f'ex1:"ez5_{today - 365}_{today}"'
    soup = await _get_soup(_BING_ENDPOINT.get(params.category, _BING_ENDPOINT["general"]), q)
    if soup is None:
        return EngineResult()
    if params.category == "images":
        return EngineResult(results=_parse_bing_images(soup, num_results))
    if params.category == "videos":
        return EngineResult(results=_parse_bing_videos(soup, num_results))
    if params.category == "news":
        return EngineResult(results=_organic(soup, ".news-card, .newsitem, div.newsitem", ("a.title", "a[href]"), ".snippet", real_url=_bing_real_url, type_="news"))
    return EngineResult(
        results=_organic(soup, "li.b_algo", ("h2 a", ".b_title a"), "p", real_url=_bing_real_url),
        suggestions=list(filter(None, map(_text, soup.select("#b_rs a, .b_rs a")))),
        corrections=list(filter(None, map(_text, soup.select("#sp_requery a, .sp_recourse a")))),
    )


def _parse_bing_images(soup, num_results: int) -> list[dict]:
    out: list[dict] = []
    for a in soup.select("a.iusc"):
        meta = a.get("m")
        if not meta:
            continue
        try:
            data = orjson.loads(meta)
        except Exception:
            continue
        murl = data.get("murl")
        if not murl:
            continue
        out.append(_r(murl, data.get("t", ""), "", "images", thumbnail=data.get("turl", "")))
        if len(out) >= num_results * 2:
            break
    return out


def _parse_bing_videos(soup, num_results: int) -> list[dict]:
    out: list[dict] = []
    for a in soup.select("a.mc_vtvc_link, .dg_u a[href]"):
        url = _bing_real_url(a.get("href", ""))
        if not url:
            continue
        title = a.get("aria-label") or _text(a)
        out.append(_r(url, title, "", "videos"))
        if len(out) >= num_results * 2:
            break
    return out


async def _engine_brave(query: str, num_results: int, params: SearchParams) -> EngineResult:
    q: dict = {"q": query, "source": "web"}
    if params.page > 1:
        q["offset"] = params.page - 1
    if params.safesearch:
        q["safesearch"] = "strict" if params.safesearch == 2 else "moderate"
    soup = await _get_soup("https://search.brave.com/search", q)
    if soup is None:
        return EngineResult()
    out: list[dict] = []
    for snip in soup.select("#results .snippet, #results [data-type='web']"):
        a = snip.select_one("a[href^='http']")
        if not a:
            continue
        url = a.get("href", "")
        if not url or urlparse(url).netloc.endswith("brave.com"):
            continue
        title_el = snip.select_one(".title, .snippet-title") or a
        desc = snip.select_one(".snippet-description, .snippet-content")
        out.append(_r(url, _text(title_el), _text(desc)))
    return EngineResult(results=out)


async def _engine_mojeek(query: str, num_results: int, params: SearchParams) -> EngineResult:
    q: dict = {"q": query}
    if params.page > 1:
        q["s"] = (params.page - 1) * _RESULTS_PER_PAGE + 1
    if params.safesearch:
        q["safe"] = "1"
    soup = await _get_soup("https://www.mojeek.com/search", q)
    if soup is None:
        return EngineResult()
    return EngineResult(results=_organic(soup, "ul.results-standard li, .results li", ("h2 a, a.title",), "p.s, .s"))


_YAHOO_RU_RE = re.compile(r"RU=(.+?)/RK=")


def _yahoo_real_url(href: str) -> str | None:
    m = _YAHOO_RU_RE.search(href)
    return unquote(m.group(1)) if m else _http_url(href)


async def _engine_yahoo(query: str, num_results: int, params: SearchParams) -> EngineResult:
    q: dict = {"p": query}
    if params.page > 1:
        q["b"] = (params.page - 1) * _RESULTS_PER_PAGE + 1
    soup = await _get_soup("https://search.yahoo.com/search", q)
    if soup is None:
        return EngineResult()
    return EngineResult(results=_organic(soup, "div.algo, li div.algo-sr, #web li", ("h3 a, a.d-ib",), ".compText, p", real_url=_yahoo_real_url))


async def _engine_startpage(query: str, num_results: int, params: SearchParams) -> EngineResult:
    q: dict = {"query": query}
    if params.page > 1:
        q["page"] = params.page
    soup = await _get_soup("https://www.startpage.com/sp/search", q)
    if soup is None:
        return EngineResult()
    links = ("a.w-gl__result-title, a.result-link, a[href^='http']",)
    return EngineResult(results=_organic(soup, ".w-gl__result, .result", links, ".w-gl__description, .description"))


_GOOGLE_DATE = {"day": "d1", "week": "w1", "month": "m1", "year": "y1"}


async def _engine_google(query: str, num_results: int, params: SearchParams) -> EngineResult:
    if not settings.google_search_api_key:
        return EngineResult()
    count = max(1, min(num_results, 10))
    api_params: dict = {
        "q": query,
        "key": settings.google_search_api_key,
        "cx": settings.google_search_cx,
        "num": count,
        "start": (params.page - 1) * count + 1,
        "safe": "active" if params.safesearch else "off",
    }
    if params.category == "images":
        api_params["searchType"] = "image"
    if params.time_range in _GOOGLE_DATE:
        api_params["dateRestrict"] = _GOOGLE_DATE[params.time_range]
    try:
        async with AsyncSession() as session:
            resp = await session.get("https://www.googleapis.com/customsearch/v1", params=api_params, timeout=_SEARCH_TIMEOUT)
        data = resp.json()
        if resp.status_code != 200:
            logger.warning("google_search_bad_status", status=resp.status_code, error=str((data.get("error") or {}).get("message", ""))[:200])
            return EngineResult()
        results = [_r(i["link"], i.get("title", ""), i.get("snippet", ""), params.category) for i in data.get("items", []) if i.get("link")]
        suggestions = [s.get("query", "") for s in (data.get("queries", {}) or {}).get("relatedSearch", [])]
        return EngineResult(results=results, suggestions=[s for s in suggestions if s])
    except Exception as exc:
        logger.warning("google_search_failed", error=str(exc))
        return EngineResult()


async def _fetch_instant_answers(query: str) -> tuple[list[str], list[dict]]:
    """Read (answers, infoboxes) from DuckDuckGo's Instant Answer API."""
    if not settings.search_instant_answers:
        return [], []
    try:
        async with AsyncSession(impersonate=random_impersonate(), timeout=_SEARCH_TIMEOUT) as session:
            resp = await session.get(
                "https://api.duckduckgo.com/",
                params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
                timeout=_SEARCH_TIMEOUT,
            )
        data = resp.json()
    except Exception as exc:
        logger.debug("instant_answer_failed", error=str(exc))
        return [], []
    if not isinstance(data, dict):
        return [], []
    answers = [str(data[key]) for key in ("Answer", "Definition") if data.get(key)]
    infoboxes: list[dict] = []
    if data.get("AbstractText"):
        infoboxes.append(
            {
                "title": data.get("Heading", ""),
                "content": data["AbstractText"],
                "url": data.get("AbstractURL", ""),
                "source": data.get("AbstractSource", ""),
            }
        )
    return answers, infoboxes


def _normalize_url(url: str) -> str:
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    return f"{host}{path}?{p.query}" if p.query else f"{host}{path}"


def _merge(engine_results: dict[str, list[dict]]) -> list[SearchResult]:
    by_key: dict[str, SearchResult] = {}
    for engine, results in engine_results.items():
        position = 0
        for item in results:
            url = item["url"]
            key = _normalize_url(url)
            r = by_key.get(key)
            if r is None:
                r = SearchResult(
                    url=url,
                    title=item.get("title", ""),
                    content=item.get("content", ""),
                    type=item.get("type", "general"),
                    thumbnail=item.get("thumbnail", ""),
                )
                by_key[key] = r
            else:
                if url.startswith("https") and not r.url.startswith("https"):
                    r.url = url
                if len(item.get("title", "")) > len(r.title):
                    r.title = item["title"]
                if len(item.get("content", "")) > len(r.content):
                    r.content = item["content"]
                if not r.thumbnail and item.get("thumbnail"):
                    r.thumbnail = item["thumbnail"]
            if engine in r.engines:
                continue
            position += 1
            r.engines.add(engine)
            r.positions.append(position)
    for r in by_key.values():
        weight = 1.0
        for e in r.engines:
            weight *= _ENGINE_WEIGHTS.get(e, 1.0)
        weight *= len(r.positions)
        r.score = sum(weight / p for p in r.positions)
    return sorted(by_key.values(), key=lambda r: r.score, reverse=True)


def _select_engines(provider: str, category: str) -> list[str]:
    if provider == "auto" or (provider == "google" and not settings.google_search_api_key):
        candidates = _META_ENGINES.get(category, _META_ENGINES["general"])
    elif provider in _ENGINE_CATEGORIES:
        candidates = (provider,)
    else:
        candidates = ("duckduckgo",)

    selected = [e for e in candidates if category in _ENGINE_CATEGORIES.get(e, set())]
    if not selected:
        selected = ["bing"] if category in _ENGINE_CATEGORIES["bing"] else ["duckduckgo"]
    return selected


def _fallback_engines(tried: list[str], category: str) -> list[str]:
    """Engines to try after *tried* came back empty, none when the operator chose one."""
    if "search_provider" in settings.model_fields_set:
        return []
    return [
        name
        for name in _FALLBACK_ENGINES
        if name not in tried and category in _ENGINE_CATEGORIES[name] and (name != "google" or (settings.google_search_api_key and settings.google_search_cx))
    ]


async def _run_engine(name: str, query: str, num_results: int, params: SearchParams, timeout: float | None = None):
    """Run one engine under a timeout.
    @return tuple - its result or the exception it raised, and the milliseconds taken
    """
    t0 = time.perf_counter()
    try:
        res = await asyncio.wait_for(
            globals()[f"_engine_{name}"](query, num_results, params),
            timeout=timeout or settings.search_engine_timeout,
        )
    except TimeoutError:
        logger.warning("search_engine_timeout", engine=name)
        res = TimeoutError(name)
    except Exception as exc:  # noqa: BLE001 - engine isolation
        res = exc
    return res, round((time.perf_counter() - t0) * 1000, 1)


async def _instant_answers(query: str, category: str) -> tuple[list[str], list[dict]]:
    """Instant answers for a web search, or none on failure or timeout."""
    if category != "general":
        return [], []
    try:
        return await asyncio.wait_for(_fetch_instant_answers(query), timeout=settings.search_engine_timeout)
    except Exception as exc:
        logger.debug("instant_answer_failed", error=str(exc))
        return [], []


async def search(
    query: str,
    num_results: int = 5,
    *,
    page: int = 1,
    time_range: str | None = None,
    safesearch: int = 0,
    region: str = "us-en",
    category: str = "general",
) -> dict:
    """Run the configured engines, falling back to others when the default finds nothing.
    @return dict - ranked results, answers, suggestions and per-engine status
    """
    params = SearchParams(page=page, time_range=time_range, safesearch=safesearch, region=region, category=category).normalized()
    engines = _select_engines(settings.search_provider, params.category)

    *gathered, (answers, infoboxes) = await asyncio.gather(
        *(_run_engine(name, query, num_results, params) for name in engines),
        _instant_answers(query, params.category),
    )
    engine_results: dict[str, list[dict]] = {}
    suggestions: set[str] = set()
    corrections: set[str] = set()
    unresponsive: list[str] = []
    timings: list[dict] = []

    def _collect(name: str, res, dur: float) -> None:
        timings.append({"engine": name, "duration_ms": dur})
        if not isinstance(res, EngineResult):
            logger.warning("search_engine_failed", engine=name, error=str(res))
            res = EngineResult()
        suggestions.update(res.suggestions)
        corrections.update(res.corrections)
        if res.results:
            engine_results[name] = res.results
        else:
            unresponsive.append(name)

    for name, (res, dur) in zip(engines, gathered, strict=True):
        _collect(name, res, dur)
    if not engine_results:
        deadline = time.monotonic() + settings.search_engine_timeout
        for name in _fallback_engines(engines, params.category):
            remaining = min(_FALLBACK_TIMEOUT, deadline - time.monotonic())
            if engine_results or remaining <= 0:
                break
            _collect(name, *await _run_engine(name, query, num_results, params, remaining))
        if engine_results:
            logger.warning("search_fell_back", tried=unresponsive, served_by=list(engine_results))
    merged = _merge(engine_results)[:num_results]
    results = [
        {
            "position": i + 1,
            "title": r.title,
            "link": r.url,
            "snippet": r.content,
            "type": r.type,
            "thumbnail": r.thumbnail,
            "engines": sorted(r.engines),
            "score": round(r.score, 4),
        }
        for i, r in enumerate(merged)
    ]
    return {
        "query": query,
        "page": params.page,
        "category": params.category,
        "results": results,
        "answers": answers,
        "infoboxes": infoboxes,
        "suggestions": sorted(suggestions),
        "corrections": sorted(corrections),
        "unresponsive_engines": unresponsive,
        "served_by": sorted(engine_results),
        "timings": timings,
        "number_of_results": len(results),
    }


async def search_structured(query: str, num_results: int = 5, **params) -> list[dict]:
    """Like search, but only the ranked results."""
    return (await search(query, num_results, **params))["results"]


async def search_web(query: str, num_results: int = 5, **params) -> list[str]:
    """Like search, but only the result URLs."""
    return [r["link"] for r in await search_structured(query, num_results, **params)]
