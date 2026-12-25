from __future__ import annotations

import base64
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlencode

import httpx
from pydantic import Field

from pawgrab.config import settings
from pawgrab.engine.documents.detect import FORMATS
from pawgrab.mcp.bounds import MAX_CHARS, bounded
from pawgrab.models.document import OcrMode
from pawgrab.models.monitors import Target
from pawgrab.models.scrape import PageAction

TIMEOUT = 180.0
_MAX_SIDE = 7_900
_MAX_IMAGE_BYTES = 3_500_000
_PLAIN_TEXT = {"csv", "tsv", "markdown", "html", "json", "ipynb", "xml", "text"}
_FILE_EXTENSIONS = tuple(extension for name, spec in FORMATS.items() if name not in _PLAIN_TEXT for extension in spec.extensions)

MaxChars = Annotated[int, Field(ge=1_000, le=200_000, description="Longest answer to return; longer texts and lists are cut and say so")]
Domains = Annotated[list[str] | None, Field(description="Domains such as example.com; subdomains are included")]
TimeRange = Annotated[Literal["day", "week", "month", "year"] | None, Field(description="Only recent pages")]
Pages = Annotated[str | None, Field(description="Pages, slides or sheets to read, such as 1-5,8,12-")]
Profile = Annotated[str | None, Field(description="Name of a browser profile saved on the server, to read pages as its signed-in user")]
Paths = Annotated[list[str] | None, Field(description="Regular expressions for URL paths, such as ^/docs/")]
Sitemap = Annotated[
    Literal["include", "skip", "only"] | None,
    Field(description="include: sitemap and links; skip: links only; only: sitemap only. By default one is used when the other finds nothing"),
]
Formats = Annotated[list[Literal["markdown", "html", "text"]] | None, Field(description="markdown by default")]
JobKind = Literal["batch", "agent"]
PageOutput = Literal["links", "images", "emails", "phone_numbers", "page_metadata"]
ParseRules = Annotated[
    dict[str, Any] | None,
    Field(
        description='CSS rules for named fields, returned in parsed: "h1", "a@href", or an object, e.g. '
        '{"items": {"selector": ".product", "multiple": true, "rules": {"url": "a@href", "price": {"selector": ".price", "type": "number"}}}}'
    ),
]


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}


def api_url(path: str) -> str:
    return f"{settings.mcp_api_url.rstrip('/')}{path}"


def unreachable(exc: Exception) -> dict[str, Any]:
    return {"error": f"request to Pawgrab API failed: {exc or type(exc).__name__}", "code": "api_unreachable"}


def read_body(response: httpx.Response) -> dict[str, Any]:
    """The JSON of an API response, with an error field when it failed."""
    try:
        body = response.json()
    except ValueError:
        return {"error": f"non-JSON response (HTTP {response.status_code})", "code": "bad_response"}
    if response.status_code >= 400 and isinstance(body, dict):
        body.setdefault("error", f"HTTP {response.status_code}")
    return body


async def send(method: str, path: str, **content: Any) -> httpx.Response | dict[str, Any]:
    """Send a request to the API, returning an error dict when it cannot be reached."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            return await client.request(method, api_url(path), headers=auth_headers(), **content)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return unreachable(exc)


async def call_api(method: str, path: str, **content: Any) -> dict[str, Any]:
    """Call the API, returning an error dict instead of raising."""
    response = await send(method, path, **content)
    return response if isinstance(response, dict) else read_body(response)


def _filled(body: dict) -> dict:
    """A request body without its null fields."""
    return {name: value for name, value in body.items() if value is not None}


async def _request(method: str, path: str, *, json: dict | None = None, max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """Call the API without the null fields of the body and cut the answer to max_chars."""
    return bounded(await call_api(method, path, json=json and _filled(json)), max_chars)


def build_path(base: str, *parts: str | None, **query: Any) -> str:
    """An API path of a base, IDs or names below it, and the query values that are set."""
    params = _filled(query)
    return base + "".join(f"/{quote(part, safe='')}" for part in parts if part is not None) + (f"?{urlencode(params)}" if params else "")


async def scrape(
    url: str,
    formats: list[str] | None = None,
    wait_for_js: bool | None = None,
    timeout: int = 30000,
    outputs: Annotated[list[PageOutput] | None, Field(description="Extra parts of the page to return next to its content")] = None,
    parse_rules: ParseRules = None,
    include_links: Annotated[bool, Field(description="Keep link addresses in markdown; false makes it shorter")] = True,
    pages: Pages = None,
    wait_for_selector: Annotated[str | None, Field(description="Render the page and wait until an element matching this CSS selector is visible")] = None,
    profile: Profile = None,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Read one web page, or a PDF, Office document or image at a URL, as clean markdown, html, text, or json.

    Can also list its links, images, emails, phone numbers and page metadata, or read named fields with CSS rules.
    """
    body = {"url": url, "timeout": timeout, "formats": formats or None, "wait_for_js": wait_for_js, "parse_rules": parse_rules or None}
    body |= {"document": {"pages": pages} if pages else None, "wait_for_selector": wait_for_selector or None, "profile": profile or None}
    return await _request("POST", "/scrape", json={**body, **_page_options(outputs, include_links)}, max_chars=max_chars)


def _page_options(outputs: list[PageOutput] | None, include_links: bool) -> dict[str, bool]:
    return {**{name: True for name in outputs or []}, **({} if include_links else {"include_links": False})}


async def parse(
    html: str,
    formats: list[str] | None = None,
    css_selector: str | None = None,
    url: Annotated[str | None, Field(description="Address the HTML came from, to resolve relative links")] = None,
    outputs: Annotated[list[PageOutput] | None, Field(description="Extra parts of the page to return next to its content")] = None,
    parse_rules: ParseRules = None,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Convert raw HTML you already have to clean output formats without fetching it."""
    body = {"html": html, "url": url or None, "formats": formats or None, "css_selector": css_selector or None, "parse_rules": parse_rules or None}
    return await _request("POST", "/parse", json={**body, **_page_options(outputs, True)}, max_chars=max_chars)


async def parse_file(
    path: Annotated[str, Field(description="Path of the file on the computer this MCP server runs on")],
    pages: Pages = None,
    ocr: Annotated[OcrMode, Field(description="Reading of scans: off, local engine, auto (local, else a language model) or force (every page)")] = OcrMode.AUTO,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Convert a local PDF, Office, OpenDocument, RTF, e-book, e-mail or image file to markdown.

    For a document at a URL use scrape. Plain text files are not accepted.
    """
    file = Path(path).expanduser()
    if file.suffix.lower() not in _FILE_EXTENSIONS:
        return {"error": f"not a document this tool reads; use one of {' '.join(_FILE_EXTENSIONS)}", "code": "unsupported_document"}
    try:
        with file.open("rb") as content:
            body = await call_api("POST", "/parse/file", files={"file": (file.name, content)}, data=_filled({"pages": pages or None, "ocr": ocr.value}))
    except OSError as exc:
        return {"error": f"cannot read {path}: {exc.strerror}", "code": "file_unreadable"}
    return bounded(body, max_chars)


def _picture(data: bytes, kind: str, warnings: list[str]) -> Any:
    from pawgrab.mcp.server import image_class

    if len(data) > _MAX_IMAGE_BYTES:
        return {"error": f"the screenshot has {len(data)} bytes, too many to show; capture a smaller part with selector or full_page=false", "code": "response_too_large"}
    picture = image_class()(data=data, format=kind)
    return [picture, *warnings] if warnings else picture


async def screenshot(
    url: Annotated[str | None, Field(description="Page to open and capture")] = None,
    session_id: Annotated[str | None, Field(description="Capture the page of this open browser session instead")] = None,
    full_page: Annotated[bool, Field(description=f"With url, capture the page from the top to {_MAX_SIDE} pixels down, not only the first screen")] = False,
    selector: Annotated[str | None, Field(description="With url, only capture the first element matching this CSS selector")] = None,
    mobile: Annotated[bool, Field(description="With url, browse as a phone")] = False,
    dark: Annotated[bool, Field(description="With url, ask for the page's dark color scheme")] = False,
) -> Any:
    """See a web page as an image. Give url, or session_id for a session from browser_open. To read a page's text use scrape."""
    if bool(url) == bool(session_id):
        return {"error": "give either url or session_id", "code": "validation_error"}
    if session_id:
        response = await send("GET", build_path("/browser/sessions", session_id, "screenshot"))
        if isinstance(response, dict):
            return response
        return read_body(response) if response.status_code >= 400 else _picture(response.content, "png", [])
    options = {"format": "jpeg", "quality": 75, "selector": selector or None}
    if full_page and not selector:
        options["clip"] = {"x": 0, "y": 0, "width": _MAX_SIDE // 2, "height": _MAX_SIDE}
    body = {"url": url, "screenshot": True, "screenshot_options": _filled(options), "mobile": mobile or None, "color_scheme": "dark" if dark else None, "block_popups": True}
    if not full_page and not selector:
        body["screenshot_fullpage"] = False
    page = await call_api("POST", "/scrape", json=_filled(body))
    warnings = page.get("warnings") or []
    if not page.get("screenshot_base64"):
        return {"error": page.get("error") or "; ".join(warnings) or "the page gave no screenshot", **_filled({name: page.get(name) for name in ("code", "details")})}
    return _picture(base64.b64decode(page["screenshot_base64"]), "jpeg", warnings)


async def agent(
    prompt: str,
    urls: list[str] | None = None,
    schema: dict[str, Any] | None = None,
    effort: str = "medium",
    allowed_domains: Domains = None,
    only_urls: Annotated[bool, Field(description="Read the given urls and nothing else")] = False,
    background: Annotated[bool, Field(description="Return a job id at once instead of waiting; use it for high effort and read the result with job_status")] = False,
) -> dict[str, Any]:
    """Navigate pages step by step to satisfy a goal and optional JSON schema. Slower than the other tools; for a question the web can answer, use answer."""
    body = {"prompt": prompt, "effort": effort, "urls": urls or None, "schema": schema or None, "allowed_domains": allowed_domains or None, "only_urls": only_urls or None}
    return await _request("POST", "/agent/jobs" if background else "/agent", json=body)


async def index_search(query: str, k: int = 10) -> dict[str, Any]:
    """Search the local index of already-scraped pages without a live fetch."""
    return await _request("POST", "/index/search", json={"query": query, "k": k})


async def search(
    query: str,
    num_results: Annotated[int, Field(ge=1, le=10)] = 5,
    exclude_domains: Domains = None,
    include_domains: Domains = None,
    vertical: Annotated[
        Literal["web", "news", "papers", "developer", "government"],
        Field(description="The web, dated news, research papers, developer sources (repositories, issues, Q&A, packages, docs) or official government sites"),
    ] = "web",
    time_range: TimeRange = None,
    from_date: Annotated[str | None, Field(description="Earliest publication date, YYYY-MM-DD; only for news, papers and government")] = None,
    to_date: Annotated[str | None, Field(description="Latest publication date, YYYY-MM-DD; only for news, papers and government")] = None,
    sort: Annotated[Literal["relevance", "date"], Field(description="date puts the newest first; not for web")] = "relevance",
    highlights: Annotated[bool, Field(description="Add the passages of each page that match the query best to search_results")] = False,
    scrape: Annotated[bool, Field(description="Return the full markdown of every result page; false is faster and much shorter")] = True,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Search the web, news, papers, developer sources or government sites and scrape each result.

    Use scrape=false to only find pages, and scrape=false with highlights=true to compare what they say.
    """
    return await _request(
        "POST",
        "/search",
        json={
            "query": query,
            "num_results": num_results,
            "exclude_domains": exclude_domains or None,
            "include_domains": include_domains or None,
            "vertical": None if vertical == "web" else vertical,
            "time_range": time_range,
            "from_date": from_date or None,
            "to_date": to_date or None,
            "sort": None if sort == "relevance" else sort,
            "highlights": highlights or None,
            "scrape": None if scrape else False,
        },
        max_chars=max_chars,
    )


async def answer(
    question: str,
    schema: Annotated[dict[str, Any] | None, Field(description="JSON schema for a structured answer in data, on top of the written one")] = None,
    urls: Annotated[list[str] | None, Field(description="Pages to read before any search result, up to 10")] = None,
    include_domains: Domains = None,
    exclude_domains: Domains = None,
    time_range: TimeRange = None,
    depth: Annotated[Literal["fast", "standard", "deep"], Field(description="Reads up to 4, 8 or 16 pages")] = "standard",
) -> dict[str, Any]:
    """Answer a question from web pages, with numbered citations and the passage behind each. The Pawgrab server needs a language model; without one use search."""
    body = {"question": question, "depth": depth, "time_range": time_range, "schema": schema or None, "urls": urls or None}
    return await _request("POST", "/answer", json={**body, "include_domains": include_domains or None, "exclude_domains": exclude_domains or None})


async def paper(
    id: Annotated[str, Field(description="arxiv:1706.03762, doi:10.1038/x, pmid:34265844, pmcid:PMC8371605, openalex:W3177828909, or a link to the paper")],
    query: Annotated[str | None, Field(description="Return the passages of the paper that match, or rank the related papers by this")] = None,
    related: Annotated[
        Literal["similar", "citations", "references"] | None, Field(description="List papers similar to it, papers citing it, or papers it cites, instead of the paper")
    ] = None,
    limit: Annotated[int | None, Field(ge=1, le=50, description="Passages, 5 by default and at most 20, or related papers, 10 by default and at most 50")] = None,
) -> dict[str, Any]:
    """Look up one research paper by id, search inside its text, or list related papers. To find papers by topic, use search with vertical=papers."""
    if related:
        return await _request("GET", build_path("/papers/related", id=id, mode=related, query=query or None, limit=limit))
    return await _request("GET", build_path("/papers", id=id, query=query or None, limit=limit))


async def brand(
    target: Annotated[str, Field(description="Domain, page URL or, for the identity view, a work email address")],
    view: Annotated[
        Literal["identity", "styleguide"],
        Field(description="identity: name, logos, colors, fonts, social profiles and contacts; styleguide: typography, colors, spacing and component CSS of the page"),
    ] = "identity",
) -> dict[str, Any]:
    """Get a company's brand identity or the design system of its website."""
    kind = "url" if target.startswith(("http://", "https://")) else "email" if "@" in target else "domain"
    if view == "styleguide" and kind == "email":
        kind, target = "domain", target.rpartition("@")[2]
    return await _request("POST", "/brand" if view == "identity" else "/styleguide", json={kind: target})


async def product(url: str) -> dict[str, Any]:
    """Get the name, price, stock, rating, identifiers and variants of the product on a shop page. Not for lists of products."""
    return await _request("POST", "/product", json={"url": url})


async def extract_site(
    url: str,
    limit: Annotated[int, Field(ge=1, le=500, description="Most items where the page has a list, such as reviews, comments or answers")] = 20,
) -> dict[str, Any]:
    """Get structured data of a page on a well-known site instead of its text.

    Handles App Store and Google Play apps, Hacker News, PyPI, npm, crates.io, Docker Hub, Wikipedia, Stack Exchange, arXiv, OpenStreetMap,
    Bluesky, Mastodon, GitHub repositories, Reddit, YouTube transcripts, and RSS or Atom feeds. For any other page use scrape.
    """
    return await _request("POST", "/extract/site", json={"url": url, "limit": limit})


async def create_monitor(
    name: str,
    target: Annotated[Target, Field(description="What to watch: a page's text, a sitemap's URLs, fields extracted with a JSON schema, or the results of a search")],
    interval_minutes: Annotated[int | None, Field(ge=1, le=525_600, description="Minutes between runs; once a day when neither this nor cron is given")] = None,
    cron: Annotated[str | None, Field(description="Five-field cron expression, used instead of interval_minutes")] = None,
    timezone: Annotated[str | None, Field(description="Time zone of cron, such as Europe/Paris; UTC by default")] = None,
    goal: Annotated[str | None, Field(description="The changes that matter, in plain language; needs a language model on the server")] = None,
    webhook_url: Annotated[str | None, Field(description="URL to POST changes and failures to")] = None,
) -> dict[str, Any]:
    """Watch something on the web for changes on a schedule. The first run stores a baseline; read later changes with check_monitors."""
    schedule = _filled({"interval_minutes": interval_minutes, "cron": cron, "timezone": timezone})
    config = {"name": name, "target": target.model_dump(mode="json", exclude_unset=True), "schedule": schedule or None}
    return await _request("POST", "/monitors", json={**config, "goal": goal or None, "webhook_url": webhook_url or None})


async def check_monitors(
    monitor_id: Annotated[str | None, Field(description="Monitor to read; leave out to list all monitors")] = None,
    page: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=100, description="Monitors or changes per page")] = 10,
) -> dict[str, Any]:
    """List the monitors, or get one monitor's health and its latest changes with their diffs."""
    if not monitor_id:
        return await _request("GET", build_path("/monitors", page=page, limit=limit))
    path = build_path("/monitors", monitor_id)
    monitor = await call_api("GET", path)
    if "error" in monitor:
        return monitor
    return bounded({"monitor": monitor, **await call_api("GET", build_path(f"{path}/changes", page=page, limit=limit))})


async def control_monitor(monitor_id: str, action: Literal["run", "pause", "resume", "delete"]) -> dict[str, Any]:
    """Run a monitor now, pause or resume its schedule, or delete it with its history."""
    path = build_path("/monitors", monitor_id)
    if action == "run":
        return await _request("POST", f"{path}/run")
    if action == "delete":
        return await _request("DELETE", path)
    return await _request("PATCH", path, json={"status": "paused" if action == "pause" else "active"})


async def map_site(
    url: str,
    limit: int = 100,
    search: str | None = None,
    include_paths: Paths = None,
    exclude_paths: Paths = None,
    sitemap: Sitemap = None,
    details: Annotated[bool, Field(description="Also return the title, description and modification date known for each URL")] = False,
) -> dict[str, Any]:
    """Discover URLs for a site via its sitemap or a shallow crawl, optionally ranked by a query."""
    body = {"url": url, "limit": limit, "search": search or None, "include_path_patterns": include_paths or None, "exclude_path_patterns": exclude_paths or None}
    return await _request("POST", "/map", json={**body, "sitemap": sitemap, "include_metadata": details or None})


async def crawl(
    url: str,
    max_pages: int = 10,
    max_depth: int = 2,
    include_paths: Paths = None,
    exclude_paths: Paths = None,
    sitemap: Sitemap = None,
    ignore_query_parameters: Annotated[bool, Field(description="Treat URLs that differ only in their query string as one page")] = False,
    profile: Profile = None,
) -> dict[str, Any]:
    """Start an async crawl of a site, following its links; returns a job id to poll with crawl_status. For URLs you already know use batch_scrape."""
    body = {"url": url, "max_pages": max_pages, "max_depth": max_depth, "include_path_patterns": include_paths or None, "exclude_path_patterns": exclude_paths or None}
    return await _request("POST", "/crawl", json={**body, "sitemap": sitemap, "ignore_query_parameters": ignore_query_parameters or None, "profile": profile or None})


FailedPages = Annotated[bool, Field(description="List the pages that failed, with the reason, instead of the results")]


def _job_path(kind: str, job_id: str, page: int, limit: int, failed_pages: bool) -> str:
    return build_path(f"/{kind}", job_id, "errors" if failed_pages else None, page=page, limit=limit)


async def crawl_status(job_id: str, page: int = 1, limit: int = 10, failed_pages: FailedPages = False, max_chars: MaxChars = MAX_CHARS) -> dict[str, Any]:
    """Get the status of a crawl job and one page of its results; fetch the next page while has_next is true."""
    return await _request("GET", _job_path("crawl", job_id, page, limit, failed_pages), max_chars=max_chars)


async def batch_scrape(urls: Annotated[list[str], Field(min_length=1)], formats: Formats = None, profile: Profile = None) -> dict[str, Any]:
    """Scrape many known URLs in one background job; returns a job id to poll with job_status. For one or a few pages use scrape."""
    body = {"urls": urls, "formats": formats or None, "scrape_options": {"profile": profile} if profile else None, "ignore_invalid_urls": True}
    return await _request("POST", "/batch/scrape", json=body)


async def job_status(
    job_id: str,
    kind: JobKind,
    page: Annotated[int, Field(ge=1, description="Page of a batch's results")] = 1,
    limit: Annotated[int, Field(ge=1, le=200, description="Results of a batch per page")] = 10,
    failed_pages: FailedPages = False,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Get the status and results of a job from batch_scrape, or from agent with background=true. For crawls use crawl_status."""
    if kind == "agent":
        return await _request("GET", build_path("/agent/jobs", job_id), max_chars=max_chars)
    return await _request("GET", _job_path("batch", job_id, page, limit, failed_pages), max_chars=max_chars)


async def cancel_job(job_id: str, kind: Literal["crawl", "batch", "agent"]) -> dict[str, Any]:
    """Stop a crawl, batch or background agent job. What it has so far stays readable."""
    return await _request("DELETE", build_path("/agent/jobs" if kind == "agent" else f"/{kind}", job_id))


async def browser_open(
    url: Annotated[str | None, Field(description="Page to open; a blank page by default")] = None,
    profile: Profile = None,
    save_profile: Annotated[bool, Field(description="Save cookies and local storage to profile, which is created if needed, when the session is closed")] = False,
) -> dict[str, Any]:
    """Open a browser page that stays open for clicking, typing and signing in; returns its id and content.

    Continue with browser_act, look at it with screenshot, and end it with browser_close. To only read a page use scrape.
    """
    return await _request("POST", "/browser/sessions", json={"url": url or None, "profile": profile or None, "save_profile": save_profile or None})


async def browser_act(
    session_id: str,
    actions: Annotated[
        list[PageAction] | None,
        Field(
            description='Actions run in order, e.g. [{"type": "type", "selector": "#q", "text": "shoes"}, {"type": "press_key", "text": "Enter"}, {"type": "wait", "amount": 1000}]'
        ),
    ] = None,
    url: Annotated[str | None, Field(description="Page to open before the actions")] = None,
    formats: Annotated[Formats, Field(description="How to return the page; use html to find selectors")] = None,
    max_chars: MaxChars = MAX_CHARS,
) -> dict[str, Any]:
    """Open a URL or run actions in a browser session, then return the page as it is now. action_warnings lists the actions that failed."""
    steps = [action.model_dump(mode="json", exclude_none=True) for action in actions or []]
    body = {"url": url or None, "actions": steps or None, "formats": formats or None}
    return await _request("POST", build_path("/browser/sessions", session_id, "interact"), json=body, max_chars=max_chars)


async def browser_close(session_id: str) -> dict[str, Any]:
    """End a browser session, saving its profile first when it was opened with save_profile."""
    return await _request("DELETE", build_path("/browser/sessions", session_id))
