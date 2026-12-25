from __future__ import annotations

import re
from typing import Annotated
from urllib.parse import quote, unquote, unquote_plus

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from pawgrab.api.scrape import scrape
from pawgrab.api.search import search
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse, OutputFormat, TimeRange
from pawgrab.models.scrape import ScrapeRequest, ScrapeResponse
from pawgrab.models.search import SearchRequest, SearchResponse

router = APIRouter()
_READ_OPTIONS = {
    "_format": "formats",
    "_selector": "css_selector",
    "_exclude": "excluded_selector",
    "_main": "only_main_content",
    "_js": "wait_for_js",
    "_timeout": "timeout",
    "_cache_ttl": "cache_ttl",
    "_session": "session_id",
}
_TEXT_FORMATS = (OutputFormat.MARKDOWN, OutputFormat.HTML, OutputFormat.TEXT)
_RESPONSES = {
    200: {"description": "Text, or JSON when the Accept header asks for application/json", "content": {"text/plain": {}, "text/markdown": {}, "application/json": {}}},
    403: {"model": ErrorResponse, "description": "Blocked by robots.txt or by the domain limits of the API key"},
    422: {"model": ErrorResponse, "description": "Validation error"},
    502: {"model": ErrorResponse, "description": "The page or the search could not be read"},
}
_READ_PARAMETERS = [
    {"name": "_format", "in": "query", "schema": {"type": "string", "enum": [f.value for f in _TEXT_FORMATS], "default": "markdown"}},
    {"name": "_selector", "in": "query", "description": "CSS selector of the part to read", "schema": {"type": "string"}},
    {"name": "_exclude", "in": "query", "description": "CSS selector of elements to leave out", "schema": {"type": "string"}},
    {"name": "_main", "in": "query", "description": "false reads the whole page instead of its main content", "schema": {"type": "boolean", "default": True}},
    {"name": "_js", "in": "query", "description": "true always renders in a browser, false never does", "schema": {"type": "boolean"}},
    {"name": "_timeout", "in": "query", "description": "Milliseconds", "schema": {"type": "integer", "default": 30000}},
    {"name": "_cache_ttl", "in": "query", "description": "Accept a cached copy up to this many seconds old", "schema": {"type": "integer"}},
    {"name": "_session", "in": "query", "description": "Session whose cookies to send", "schema": {"type": "string"}},
]


def _raw_tail(request: Request, prefix: str) -> str:
    """What follows the prefix in the path, still percent-encoded."""
    raw = request.scope.get("raw_path") or quote(request.scope["path"]).encode()
    return raw.decode("latin-1").partition(prefix)[2]


def _read_target(request: Request) -> tuple[str, dict[str, str]]:
    """Split a request into the page to read and the options, which start with an underscore.

    @return tuple - the URL with the rest of the query string, and the raw option values
    """
    url = _raw_tail(request, "/r/")
    if re.match(r"https?%3a", url, re.I):
        url = unquote(url)
    url = re.sub(r"^(https?):/+", r"\1://", url, flags=re.I)
    if url and not re.match(r"[a-z][a-z0-9+.-]*://", url, re.I):
        url = f"https://{url}"
    options, rest = {}, []
    for part in request.scope["query_string"].decode("latin-1").split("&"):
        name, _, value = part.partition("=")
        if name in _READ_OPTIONS:
            options[name] = unquote_plus(value)
        elif part:
            rest.append(part)
    if rest:
        url += ("&" if "?" in url else "?") + "&".join(rest)
    return url, options


def _build(model, fields: dict, names: dict[str, str]):
    """Validate a request model, naming the query options in its errors."""
    try:
        return model(**fields)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError([{**e, "loc": ("query", names.get(str(e["loc"][0]), e["loc"][0]))} for e in errors]) from None


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("Accept", "").lower()


def _text(request: Request, body: str) -> PlainTextResponse:
    """A text answer that browsers display and never run as HTML."""
    markdown = "text/markdown" in request.headers.get("Accept", "").lower()
    return PlainTextResponse(body, media_type="text/markdown" if markdown else "text/plain", headers={"X-Content-Type-Options": "nosniff"})


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())


@router.get("/r/{url:path}", tags=["Scrape"], response_model=ScrapeResponse, responses=_RESPONSES, openapi_extra={"parameters": _READ_PARAMETERS})
async def read_url(request: Request, url: str):
    """Read the page whose address follows /r/ and return it as Markdown text.

    The address may be plain or percent-encoded, and https:// may be left out. Query parameters belong to the page, except the options below.
    Accept: application/json returns the same JSON as POST /scrape.
    """
    target, options = _read_target(request)
    chosen = options.get("_format", OutputFormat.MARKDOWN.value)
    if chosen not in _TEXT_FORMATS:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, f"_format must be one of: {', '.join(_TEXT_FORMATS)}")
    fields = {_READ_OPTIONS[name]: value for name, value in options.items()}
    page = await scrape(_build(ScrapeRequest, {"url": target, **fields, "formats": [chosen]}, {field: name for name, field in _READ_OPTIONS.items()}))
    if _wants_json(request):
        return page
    if not page.success:
        raise PawgrabError(502, ErrorCode.FETCH_FAILED, page.error or "The page could not be read")
    content = getattr(page, chosen) or ""
    if chosen != OutputFormat.MARKDOWN:
        return _text(request, content)
    title = _one_line(page.metadata.title if page.metadata else "")
    status = page.metadata.status_code if page.metadata else 200
    head = (f"Title: {title}\n" if title else "") + f"URL: {page.url}\n" + (f"Status: {status}\n" if status >= 400 else "")
    return _text(request, f"{head}\n{content.strip()}\n")


def _search_markdown(found: SearchResponse) -> str:
    """Search results as a numbered Markdown list, with the pages below it if they were read."""
    lines = [f"# Search results for {_one_line(found.query)}", ""]
    for i, item in enumerate(found.search_results, 1):
        title = re.sub(r"([\[\]\\])", r"\\\1", _one_line(item.get("title")) or item["link"])
        lines.append(f"{i}. [{title}](<{item['link']}>)")
        if snippet := _one_line(item.get("snippet")):
            lines.append(f"   {snippet}")
    if not found.search_results:
        lines.append("No results.")
    for page in found.results:
        title = _one_line(page.metadata.title if page.metadata else "") or page.url
        lines += ["", "---", "", f"## {title}", "", f"URL: {page.url}", "", (page.markdown or "").strip()]
    return "\n".join(lines) + "\n"


@router.get("/s/{query:path}", tags=["Search"], response_model=SearchResponse, responses=_RESPONSES)
async def search_web(
    request: Request,
    query: str,
    num: int = Query(default=5, description="Number of results, 1 to 10"),
    page: int = Query(default=1),
    site: Annotated[list[str] | None, Query(description="Only results from this domain; repeat for several")] = None,
    time_range: TimeRange | None = None,
    region: str = Query(default="us-en"),
    read: bool = Query(default=False, description="Also read each result page and add its Markdown"),
):
    """Search the web for the words that follow /s/ and return the results as Markdown text.

    Separate words with + or %20. Accept: application/json returns the same JSON as POST /search.
    """
    fields = {
        "query": unquote_plus(_raw_tail(request, "/s/")).strip(),
        "num_results": num,
        "page": page,
        "include_domains": site,
        "time_range": time_range,
        "region": region,
        "scrape": read,
    }
    found = await search(_build(SearchRequest, fields, {"num_results": "num", "include_domains": "site"}))
    return found if _wants_json(request) else _text(request, _search_markdown(found))
