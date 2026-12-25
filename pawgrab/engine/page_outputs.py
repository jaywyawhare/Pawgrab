from __future__ import annotations

import asyncio
import base64
import math
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urldefrag, urlencode, urlsplit

import structlog
from lxml import etree

from pawgrab.engine.cleaner import apply_selectors
from pawgrab.engine.contacts import MAX_CONTACTS, find_emails, find_phone_numbers
from pawgrab.engine.image_size import MAX_PROBES, probe_dimensions
from pawgrab.engine.links import absolute_url, image_source, is_tracking_pixel, page_base
from pawgrab.engine.media import _CSS_URL
from pawgrab.engine.page_details import read_details
from pawgrab.engine.parse_rules import apply_rules
from pawgrab.models.page_outputs import PageImage, PageLink, PageOutputOptions, PageOutputs, RawBody, ScrapeOutputOptions, ScrapeOutputs
from pawgrab.utils.text import inline_text, parse_document
from pawgrab.utils.url_safety import site_of

if TYPE_CHECKING:
    from pawgrab.engine.fetcher import FetchResult

logger = structlog.get_logger()
MAX_RAW_BYTES = 10 * 1024 * 1024
_MAX_LINKS = 5000
_MAX_IMAGES = 1000
_MAX_LINK_TEXT = 1000
_PROBE_BUDGET_S = 15
_READ_BUDGET_S = 10
_SIZE_PARAMETERS = frozenset({"w", "h", "width", "height", "resize", "fit", "size", "dpr", "q", "quality"})
_SIZE_SUFFIX = re.compile(r"[-_](\d{2,4})x(\d{2,4})(?=\.\w{3,4}$)")


def _web_url(address: str, base: str) -> str | None:
    """Absolute form of an address, or None when it is not a web page or file."""
    url = absolute_url(address, base)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme in ("http", "https"):
        return url if parts.hostname else None
    return url if url and not parts.scheme and "://" not in base else None


def _link_text(el) -> str:
    text = inline_text(el) or el.get("aria-label") or next((img.get("alt") for img in el.iter("img") if img.get("alt")), None) or el.get("title") or el.get("alt")
    return " ".join((text or "").split())[:_MAX_LINK_TEXT]


def find_links(tree, base: str, page_url: str, deadline: float = math.inf) -> list[PageLink]:
    """Links of a page, one per address, without those that stay on the page itself.
    @param deadline float - monotonic time to stop reading
    """
    page, site = urldefrag(page_url)[0], site_of(urlsplit(base).hostname or "")
    found: dict[str, PageLink] = {}
    for el in tree.iter("a", "area"):
        href = (el.get("href") or "").strip()
        if not href or href.startswith("#") or not (url := _web_url(href, base)):
            continue
        address, fragment = urldefrag(url)
        if fragment and address == page:
            continue
        if known := found.get(url):
            known.text = known.text or _link_text(el)
            continue
        if len(found) >= _MAX_LINKS or time.monotonic() >= deadline:
            break
        host = urlsplit(url).hostname
        found[url] = PageLink(url=url, text=_link_text(el), rel=(el.get("rel") or "").lower().split(), internal=not host or site_of(host) == site)
    return list(found.values())


def _picture_key(url: str) -> tuple[str, float]:
    """What a picture's address has in common with its other sizes, and how large this one is."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    sizing = [(name, value) for name, value in query if name.lower() in _SIZE_PARAMETERS and re.fullmatch(r"[\d.,x]{1,12}|(?:cover|contain|crop|clip|max|fill)", value)]
    rest = [pair for pair in query if pair not in sizing]
    suffix = _SIZE_SUFFIX.search(parts.path)
    path = _SIZE_SUFFIX.sub("", parts.path)
    width = next((float(value) for name, value in sizing if name.lower() in ("w", "width") and re.fullmatch(r"\d{1,6}", value)), None)
    size = float(suffix[1]) if suffix else width if width else 0.0 if sizing else math.inf
    return parts._replace(path=path, query=urlencode(rest), fragment="").geturl(), size


def _pixels(value: str | None) -> int | None:
    match = re.fullmatch(r"\s*(\d{1,5})(?:\.\d+)?\s*(?:px)?\s*", value or "")
    return int(match[1]) or None if match else None


def _image_candidates(tree):
    """Yield (address, kind, element) for everything on the page that shows a picture."""
    for el in tree.iter():
        match el.tag:
            case "img":
                if not is_tracking_pixel(el):
                    yield image_source(el), "img", el
            case "input" if (el.get("type") or "").lower() == "image":
                yield el.get("src"), "img", el
            case "video":
                yield el.get("poster"), "poster", None
            case "image":
                yield el.get("href") or el.get("xlink:href"), "svg", el
        if isinstance(el.tag, str) and "url(" in (style := el.get("style") or ""):
            for groups in _CSS_URL.findall(style):
                yield "".join(groups), "background", None


def find_images(tree, base: str) -> list[PageImage]:
    """Images of a page, keeping the largest version of each picture."""
    found: dict[str, tuple[PageImage, float]] = {}
    for address, kind, el in _image_candidates(tree):
        address = (address or "").strip()
        if not address or address.startswith("#") or not (url := _web_url(address, base)):
            continue
        key, size = _picture_key(url)
        known, known_size = found.get(key, (None, -1.0))
        if known is None and len(found) >= _MAX_IMAGES:
            break
        alt = " ".join(el.get("alt").split()) if el is not None and el.get("alt") is not None else None
        if size > known_size:
            width, height = (_pixels(el.get("width")), _pixels(el.get("height"))) if el is not None else (None, None)
            image = PageImage(url=url, alt=alt, width=width, height=height, dimensions="declared" if width and height else None, source=kind)
            image.alt = alt or (known.alt if known and known.alt is not None else alt)
            found[key] = image, size
        else:
            known.alt = known.alt or alt
    return [image for image, _ in found.values()]


def _document(html: str):
    try:
        return parse_document(html)
    except etree.ParserError:
        return parse_document("<html></html>")


def read_page(html: str, url: str, options: PageOutputOptions, *, filters: dict[str, Any] | None = None) -> tuple[PageOutputs, list[str]]:
    """Collect the requested outputs from a page.
    @param filters dict - css_selector, excluded_selector and excluded_tags; page_metadata always describes the whole page
    @return tuple - the outputs and warnings
    """
    outputs, warnings = PageOutputs(), []
    collecting = options.links or options.images or options.emails or options.phone_numbers
    if not (collecting or options.page_metadata or options.parse_rules) or not html.strip():
        return outputs, warnings
    tree = _document(html)
    deadline = time.monotonic() + _READ_BUDGET_S
    base = page_base(tree, url)
    if options.page_metadata:
        outputs.page_metadata = read_details(tree, base, deadline)
    if filters and any(filters.values()):
        html, _ = apply_selectors(html, filters.get("excluded_tags"), filters.get("excluded_selector"), filters.get("css_selector"))
        tree = _document(html)
    if options.links:
        outputs.links = find_links(tree, base, url, deadline)
    if time.monotonic() >= deadline:
        warnings.append("links or page_metadata stopped early: the page takes too long to read")
    if options.images:
        outputs.images = find_images(tree, base)
    if options.emails:
        outputs.emails = find_emails(tree, html)
    if options.phone_numbers:
        outputs.phone_numbers = find_phone_numbers(tree, html)
    for name, limit in (("links", _MAX_LINKS), ("images", _MAX_IMAGES), ("emails", MAX_CONTACTS), ("phone_numbers", MAX_CONTACTS)):
        if len(getattr(outputs, name) or ()) >= limit:
            warnings.append(f"{name} stopped at {limit}")
    if options.parse_rules:
        outputs.parsed, rule_warnings = apply_rules(html, options.parse_rules, base)
        warnings += rule_warnings
    return outputs, warnings


def assign_outputs(response, outputs: PageOutputs) -> None:
    """Copy the collected outputs onto a response model."""
    for name in type(outputs).model_fields:
        if (value := getattr(outputs, name)) is not None:
            setattr(response, name, value)


def add_raw(response: ScrapeOutputs, result: FetchResult, html: str, options: ScrapeOutputOptions) -> list[str]:
    """Attach the page as it was received.
    @return list[str] - warnings about parts that could not be attached
    """
    warnings = []
    if options.raw_html:
        if result.content_bytes is not None:
            warnings.append("raw_html is not available: the response is not an HTML page")
        elif len(html) > MAX_RAW_BYTES:
            warnings.append(f"raw_html left out: the page is larger than {MAX_RAW_BYTES // 1024 // 1024} MB")
        else:
            response.raw_html = html
    if options.raw_base64:
        body = result.content_bytes if result.content_bytes is not None else result.body_bytes
        if body is None:
            warnings.append("raw_base64 is not available: the original response body could not be read")
        elif len(body) > MAX_RAW_BYTES:
            warnings.append(f"raw_base64 left out: the body is larger than {MAX_RAW_BYTES // 1024 // 1024} MB")
        else:
            response.raw_base64 = RawBody(content_type=result.header("content-type"), size=len(body), base64=base64.b64encode(body).decode())
    return warnings


async def add_page_outputs(response, result: FetchResult, raw_html: str, options: ScrapeOutputOptions, *, filters: dict[str, Any], budget_s: float) -> None:
    """Attach every requested output to a scrape response; a failed one becomes a warning.
    @param raw_html str - the page before frames were inlined
    @param budget_s float - seconds left for reading image sizes
    """
    response.warnings += await asyncio.to_thread(add_raw, response, result, raw_html, options)
    if not response.success and result.challenge and result.challenge.detected:
        return
    if options.image_dimensions:
        options = options.model_copy(update={"images": True})
    try:
        outputs, warnings = await asyncio.to_thread(read_page, result.html or "", result.url, options, filters=filters)
    except Exception as exc:
        logger.warning("page_outputs_failed", url=result.url, error=str(exc))
        response.warnings.append(f"Page outputs could not be read: {type(exc).__name__}")
        return
    assign_outputs(response, outputs)
    response.warnings += warnings
    if options.image_dimensions and response.images:
        left = await probe_dimensions(response.images, min(_PROBE_BUDGET_S, budget_s))
        if left:
            response.warnings.append(f"{left} image(s) have no known size; at most {MAX_PROBES} files are read per page")
