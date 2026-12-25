from __future__ import annotations

import asyncio
import html as html_lib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from urllib.parse import parse_qs, urljoin, urlsplit

import structlog

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.engine.fusion import canonical_url, domain_allowed, fuse, scoped_search
from pawgrab.engine.papers import PAPER_SOURCES, paper_keys, rank_by_text
from pawgrab.engine.public_api import api_get, iso_date, keywords, snippet
from pawgrab.engine.search_provider import _region_to_market
from pawgrab.engine.sites.http import iso_time
from pawgrab.utils.text import visible_text
from pawgrab.utils.url_safety import host_matches
from pawgrab.utils.xmlsafe import safe_fromstring

logger = structlog.get_logger()

_WINDOW_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}
_POOL = 15
_SOURCE_TIMEOUT = 10.0
_NOTES = ("answers", "infoboxes", "suggestions", "corrections", "unresponsive_engines", "served_by", "timings")
_GITHUB = "https://api.github.com/search"

_GOV_DOMAINS = {
    "us": ("gov", "mil"),
    "uk": ("gov.uk", "nhs.uk", "parliament.uk"),
    "ca": ("gc.ca", "canada.ca"),
    "au": ("gov.au",),
    "nz": ("govt.nz",),
    "in": ("gov.in", "nic.in"),
    "ie": ("gov.ie",),
    "sg": ("gov.sg",),
    "za": ("gov.za",),
    "fr": ("gouv.fr", "service-public.fr"),
    "de": ("bund.de", "bundesregierung.de", "bundestag.de"),
    "es": ("gob.es", "boe.es"),
    "it": ("gov.it",),
    "nl": ("overheid.nl", "rijksoverheid.nl"),
    "ch": ("admin.ch",),
    "br": ("gov.br",),
    "mx": ("gob.mx",),
    "jp": ("go.jp",),
    "kr": ("go.kr",),
    "eu": ("europa.eu",),
}
_OFFICIAL_HOST = re.compile(r"(?:^|\.)(?:gov|mil|(?:gov|mil|gouv|gob|govt|gub)\.[a-z]{2})$")
_DOC_HOST = re.compile(
    r"^(?:docs?|developers?|dev|devdocs|api|reference|learn)\.|\.readthedocs\.io$|\.rtfd\.io$|\.github\.io$|^(?:docs\.rs|pkg\.go\.dev|devdocs\.io|cppreference\.com|hexdocs\.pm|javadoc\.io)$"
)
_DOC_PATH = re.compile(r"/(?:docs?|documentation|reference|manual|api|guides?|tutorials?)(?:/|$)", re.I)


@dataclass
class SearchScope:
    num_results: int = 5
    page: int = 1
    region: str = "us-en"
    time_range: str | None = None
    safesearch: int = 0
    category: str = "general"
    from_date: str | None = None
    to_date: str | None = None
    sort: str = "relevance"
    include: list[str] | None = None
    exclude: list[str] | None = None
    kinds: list[str] = field(default_factory=list)
    web: Callable[..., Awaitable[dict]] | None = None

    @property
    def country(self) -> str:
        code = self.region.lower().split("-")[0]
        return "uk" if code == "gb" else code

    @property
    def language(self) -> str:
        return self.region.lower().split("-")[-1]

    @property
    def pool(self) -> int:
        """Results to ask each source for, enough to survive merging and filtering."""
        return min(max(self.num_results * 2, _POOL), 30)

    @property
    def since(self) -> str | None:
        """Earliest date wanted, from from_date or time_range."""
        window = _WINDOW_DAYS.get(self.time_range or "")
        start = (datetime.now(UTC).date() - timedelta(days=window)).isoformat() if window else None
        return max(filter(None, (self.from_date, start)), default=None)

    async def web_search(self, query: str, include: list[str] | None = None) -> dict:
        """The configured web engines under this scope, with *include* unless the caller set domains."""
        return await scoped_search(
            self.web,
            query,
            num_results=self.num_results,
            include=self.include or include,
            exclude=self.exclude,
            page=self.page,
            time_range=self.time_range,
            safesearch=self.safesearch,
            region=self.region,
            category=self.category,
        )


def _item(engine: str, type_: str, title: str, link: str, text: str = "", **fields) -> dict:
    """One result in the shape every source shares."""
    return {"title": " ".join(html_lib.unescape(title).split()), "link": link, "snippet": snippet(text), "type": type_, "engines": [engine], **fields}


def _utc(value: datetime) -> str:
    return (value.astimezone(UTC) if value.tzinfo else value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rss_date(value: str | None) -> str | None:
    try:
        return _utc(parsedate_to_datetime(value or ""))
    except ValueError:
        return None


async def news_bing(query: str, scope: SearchScope) -> list[dict]:
    params = {"q": query, "format": "rss", "mkt": _region_to_market(scope.region), "count": scope.pool, "first": (scope.page - 1) * scope.pool + 1}
    if scope.sort == "date":
        params["qft"] = 'sortbydate="1"'
    feed = safe_fromstring((await api_get("https://www.bing.com/news/search", params)).text)
    out = []
    for entry in feed.iter("item"):
        extra = {child.tag.rsplit("}", 1)[-1]: child.text for child in entry if child.tag.startswith("{")}
        link = entry.findtext("link") or ""
        link = (parse_qs(urlsplit(link).query).get("url") or [link])[0]
        title = entry.findtext("title") or ""
        if link.startswith("http") and title:
            published = _rss_date(entry.findtext("pubDate"))
            out.append(
                _item("bing", "news", title, link, entry.findtext("description") or "", source=extra.get("Source"), published_at=published, thumbnail=extra.get("Image") or "")
            )
    return out


async def news_gdelt(query: str, scope: SearchScope) -> list[dict]:
    words = [w for w in re.findall(r"\w+", " ".join(keywords(query))) if len(w) > 2]
    if scope.page > 1 or not words:
        return []
    params = {"query": " ".join(words) + (" sourcelang:english" if scope.language == "en" else ""), "mode": "artlist", "format": "json", "maxrecords": scope.pool}
    params["sort"] = "datedesc" if scope.sort == "date" else "hybridrel"
    if since := scope.since:
        params["startdatetime"] = f"{since.replace('-', '')}000000"
        params["enddatetime"] = f"{(scope.to_date or datetime.now(UTC).date().isoformat()).replace('-', '')}235959"
    resp = await api_get("https://api.gdeltproject.org/api/v2/doc/doc", params)
    if not resp.text.lstrip().startswith("{"):
        raise RuntimeError("GDELT rejected the query")
    out = []
    for article in resp.json().get("articles") or []:
        title = re.sub(r"\s+([,.;:!?%)])", r"\1", article.get("title") or "")
        try:
            seen = _utc(datetime.strptime(article.get("seendate") or "", "%Y%m%dT%H%M%SZ"))
        except ValueError:
            seen = None
        if title and article.get("url", "").startswith("http"):
            out.append(_item("gdelt", "news", title, article["url"], source=article.get("domain"), published_at=seen, thumbnail=article.get("socialimage") or ""))
    return out


async def _paper_source(name: str, query: str, scope: SearchScope) -> list[dict]:
    return await PAPER_SOURCES[name](query, scope.pool, scope.page, scope.since, scope.to_date)


async def _github(path: str, query: str, scope: SearchScope, qualifiers: str) -> list[dict]:
    headers = {"Accept": "application/vnd.github+json"}
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    words = [w for w in keywords(query, 6) if w not in ("AND", "OR", "NOT")]
    params = {"q": " ".join([qualifiers, *words]), "per_page": scope.pool, "page": scope.page}
    return (await api_get(f"{_GITHUB}/{path}", params, headers)).json().get("items") or []


async def dev_repos(query: str, scope: SearchScope) -> list[dict]:
    return [
        _item(
            "github",
            "repo",
            repo["full_name"],
            repo["html_url"],
            repo.get("description") or "",
            stars=repo.get("stargazers_count"),
            language=repo.get("language"),
            license=(repo.get("license") or {}).get("spdx_id"),
            published_at=repo.get("pushed_at"),
        )
        for repo in await _github("repositories", query, scope, "is:public")
    ]


async def dev_issues(query: str, scope: SearchScope) -> list[dict]:
    return [
        _item(
            "github",
            "issue",
            issue["title"],
            issue["html_url"],
            issue.get("body") or "",
            source="/".join(urlsplit(issue["html_url"]).path.split("/")[1:3]),
            state=issue.get("state"),
            comments=issue.get("comments"),
            published_at=issue.get("created_at"),
        )
        for issue in await _github("issues", query, scope, "is:issue is:public")
    ]


async def dev_questions(query: str, scope: SearchScope) -> list[dict]:
    params = {"q": " ".join(keywords(query)), "site": "stackoverflow", "order": "desc", "sort": "relevance", "pagesize": scope.pool, "page": scope.page, "filter": "withbody"}
    resp = await api_get("https://api.stackexchange.com/2.3/search/advanced", params)
    return [
        _item(
            "stackexchange",
            "question",
            question["title"],
            question["link"],
            visible_text(question.get("body") or ""),
            votes=question.get("score"),
            answers=question.get("answer_count"),
            answered=question.get("is_answered"),
            tags=question.get("tags"),
            published_at=iso_time(question.get("creation_date")),
        )
        for question in resp.json().get("items") or []
    ]


async def packages_npm(query: str, scope: SearchScope) -> list[dict]:
    params = {"text": " ".join(keywords(query)), "size": scope.pool, "from": (scope.page - 1) * scope.pool}
    found = (await api_get("https://registry.npmjs.org/-/v1/search", params)).json().get("objects") or []
    out = []
    for entry in found:
        package = entry["package"]
        links = package.get("links") or {}
        out.append(
            _item(
                "npm",
                "package",
                package["name"],
                f"https://www.npmjs.com/package/{package['name']}",
                package.get("description") or "",
                version=package.get("version"),
                license=package.get("license"),
                homepage=links.get("homepage"),
                downloads=(entry.get("downloads") or {}).get("monthly"),
                published_at=package.get("date"),
            )
        )
    return out


async def packages_crates(query: str, scope: SearchScope) -> list[dict]:
    found = (await api_get("https://crates.io/api/v1/crates", {"q": " ".join(keywords(query)), "per_page": scope.pool, "page": scope.page})).json().get("crates") or []
    return [
        _item(
            "crates.io",
            "package",
            crate["name"],
            f"https://crates.io/crates/{crate['name']}",
            crate.get("description") or "",
            version=crate.get("max_stable_version") or crate.get("max_version"),
            homepage=crate.get("documentation") or crate.get("homepage"),
            downloads=crate.get("recent_downloads"),
            published_at=crate.get("updated_at"),
        )
        for crate in found
    ]


async def packages_pypi(query: str, scope: SearchScope) -> list[dict]:
    """PyPI has no search API, so look up the packages the query names."""
    words = [w.lower() for w in keywords(query, 4) if re.fullmatch(r"[A-Za-z0-9][\w.-]{1,60}", w)]
    if scope.page > 1 or not words:
        return []
    names = dict.fromkeys(["-".join(words)] if 1 < len(words) < 4 else [])
    names.update(dict.fromkeys(words))
    replies = await asyncio.gather(*(api_get(f"https://pypi.org/pypi/{name}/json") for name in list(names)[:4]), return_exceptions=True)
    out = []
    for reply in replies:
        if isinstance(reply, BaseException):
            if "HTTP 404" not in str(reply):
                raise reply
            continue
        data = reply.json()
        info = data["info"]
        uploaded = next((f.get("upload_time_iso_8601") for f in data.get("urls") or []), None)
        links = info.get("project_urls") or {}
        docs = next((url for name, url in links.items() if "doc" in name.lower()), None) or info.get("home_page")
        out.append(
            _item(
                "pypi",
                "package",
                info["name"],
                f"https://pypi.org/project/{info['name']}/",
                info.get("summary") or "",
                version=info.get("version"),
                license=info.get("license_expression"),
                homepage=docs,
                published_at=uploaded,
            )
        )
    return out


async def dev_docs(query: str, scope: SearchScope) -> list[dict]:
    serp = await scope.web_search(f"{query} documentation")
    return [{**r, "type": "docs"} for r in serp["results"] if scope.include or _DOC_HOST.search(urlsplit(r["link"]).hostname or "") or _DOC_PATH.search(urlsplit(r["link"]).path)]


def is_official(url: str) -> bool:
    """Whether a URL belongs to a government's own domain."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return bool(_OFFICIAL_HOST.search(host)) or host_matches(url, *(d for domains in _GOV_DOMAINS.values() for d in domains))


async def gov_web(query: str, scope: SearchScope) -> list[dict]:
    serp = await scope.web_search(query, include=list(_GOV_DOMAINS.get(scope.country, _GOV_DOMAINS["us"])))
    return [{**r, "type": "government"} for r in serp["results"]]


async def gov_federal_register(query: str, scope: SearchScope) -> list[dict]:
    params = {"conditions[term]": query, "per_page": scope.pool, "page": scope.page, "order": "newest" if scope.sort == "date" else "relevance"}
    params |= {"conditions[publication_date][gte]": scope.since, "conditions[publication_date][lte]": scope.to_date}
    found = (await api_get("https://www.federalregister.gov/api/v1/documents.json", params)).json().get("results") or []
    return [
        _item(
            "federalregister",
            "government",
            doc["title"],
            doc["html_url"],
            doc.get("abstract") or "",
            source=", ".join(filter(None, (a.get("name") for a in doc.get("agencies") or []))) or None,
            document_type=doc.get("type"),
            published_at=iso_date(doc.get("publication_date")),
        )
        for doc in found
    ]


async def gov_uk(query: str, scope: SearchScope) -> list[dict]:
    fields = "title,link,description,public_timestamp,organisations"
    params = {"q": query, "count": scope.pool, "start": (scope.page - 1) * scope.pool, "fields": fields, "order": "-public_timestamp" if scope.sort == "date" else None}
    found = (await api_get("https://www.gov.uk/api/search.json", params)).json().get("results") or []
    return [
        _item(
            "gov.uk",
            "government",
            doc["title"],
            urljoin("https://www.gov.uk/", doc["link"]),
            doc.get("description") or "",
            source=", ".join(filter(None, (o.get("title") for o in doc.get("organisations") or [] if isinstance(o, dict)))) or None,
            published_at=doc.get("public_timestamp"),
        )
        for doc in found
    ]


_DEVELOPER = {
    "repos": {"github_repos": dev_repos},
    "issues": {"github_issues": dev_issues},
    "questions": {"stackexchange": dev_questions},
    "packages": {"npm": packages_npm, "crates.io": packages_crates, "pypi": packages_pypi},
    "docs": {"docs": dev_docs},
}
_WEB_SOURCES = ("web", "docs")


def _sources(vertical: str, scope: SearchScope) -> dict[str, Callable]:
    """The sources that serve a vertical under this scope."""
    if vertical == "news":
        return {"bing_news": news_bing, "gdelt": news_gdelt}
    if vertical == "papers":
        return {name: partial(_paper_source, name) for name in PAPER_SOURCES}
    if vertical == "developer":
        return {name: source for kind in scope.kinds or _DEVELOPER for name, source in _DEVELOPER[kind].items()}
    extra = {"us": {"federal_register": gov_federal_register}, "uk": {"gov.uk": gov_uk}}
    return {"web": gov_web, **extra.get(scope.country, {})}


def _web_keys(item: dict) -> list[str]:
    return [canonical_url(item["link"])]


def _news_keys(item: dict) -> list[str]:
    title = " ".join(re.findall(r"\w+", item["title"].lower()))
    return [*_web_keys(item), *([f"{item.get('published_at') or ''}"[:10] + title] if len(title) > 30 else [])]


def _in_dates(item: dict, since: str | None, until: str | None, *, undated: bool = False) -> bool:
    """Whether a result falls in the window; undated ones only pass when there is none, or with *undated*."""
    day = (item.get("published_at") or "")[:10]
    if undated and not day:
        return True
    if not since and not until:
        return True
    return bool(day) and (not since or day >= since[: len(day)]) and (not until or day <= until)


def _envelope(results: list[dict], page: int) -> dict:
    return {"page": page, "results": [{**item, "position": i} for i, item in enumerate(results, 1)], **{name: [] for name in _NOTES}}


async def multi_web_search(queries: list[str], scope: SearchScope) -> dict:
    """Run web queries at once and merge what they find, noting which queries found each page."""
    serps = await asyncio.gather(*(scope.web_search(q) for q in queries), return_exceptions=True)
    good = [(q, serp) for q, serp in zip(queries, serps, strict=True) if isinstance(serp, dict)]
    if not good:
        raise next(serp for serp in serps if isinstance(serp, BaseException))
    rankings = [[{**r, "queries": [q]} for r in serp["results"]] for q, serp in good]
    out = _envelope(fuse(rankings, _web_keys)[: scope.num_results], scope.page)
    for name in _NOTES:
        for _, serp in good:
            out[name].extend(v for v in serp.get(name) or [] if name == "timings" or v not in out[name])
    return out


async def vertical_search(vertical: str, queries: list[str], scope: SearchScope) -> dict:
    """Ask every source of a vertical each query, then merge the lists and a text match by rank fusion, without results that share no word with a query."""
    sources = _sources(vertical, scope)
    keys = {"papers": paper_keys, "news": _news_keys}.get(vertical, _web_keys)

    async def _ask(name: str, query: str) -> tuple[list[dict] | None, dict]:
        started = time.perf_counter()
        try:
            found = await asyncio.wait_for(sources[name](query, scope), min(settings.search_engine_timeout, _SOURCE_TIMEOUT))
        except Exception as exc:
            reason = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            logger.warning("vertical_source_failed", source=name, error=reason)
            found = None
        return found, {"engine": name, "duration_ms": round((time.perf_counter() - started) * 1000, 1)}

    asked = [(name, q) for q in queries for name in sources]
    replies = await asyncio.gather(*(_ask(name, q) for name, q in asked))
    if all(found is None for found, _ in replies):
        raise RuntimeError(f"no {vertical} source answered")
    web_dated = not scope.from_date and not scope.to_date
    rankings: list[list[dict]] = []
    relevant: set[str] = set()
    for query in queries:
        lists = [
            [
                {**item, **({"queries": [query]} if len(queries) > 1 else {})}
                for item in found
                if item["link"]
                and _in_dates(item, scope.since, scope.to_date, undated=name in _WEB_SOURCES and web_dated)
                and domain_allowed(item["link"], scope.include, scope.exclude)
                and access.allows(item["link"])
            ]
            for (name, q), (found, _) in zip(asked, replies, strict=True)
            if found and q == query
        ]
        matching = rank_by_text(query, fuse(lists, keys))
        rankings += [*lists, matching]
        if vertical == "papers":
            rankings.append(sorted(matching, key=lambda p: -(p.get("citation_count") or 0)))
        else:
            relevant.update(name for item in matching for name in keys(item))
    results = fuse(rankings, keys)
    if vertical != "papers":
        results = [r for r in results if not relevant.isdisjoint(keys(r))]
    if vertical == "government" and not scope.include:
        results = [r for r in results if is_official(r["link"])]
    if scope.sort == "date":
        results = sorted(results[: scope.num_results * 3], key=lambda r: r.get("published_at") or "", reverse=True)
    out = _envelope(results[: scope.num_results], scope.page)
    served = {name for (name, _), (found, _) in zip(asked, replies, strict=True) if found}
    out["served_by"] = sorted(served)
    out["unresponsive_engines"] = sorted(set(sources) - served)
    out["timings"] = [timing for _, timing in replies]
    return out
