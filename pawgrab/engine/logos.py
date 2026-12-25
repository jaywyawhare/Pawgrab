from __future__ import annotations

import asyncio
import base64
import re
from copy import deepcopy
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import orjson
import structlog

from pawgrab.engine.assets import fetch_asset
from pawgrab.engine.images import Image, UnsafeImageError, load_image, read_pixels, sanitize_svg
from pawgrab.engine.links import absolute_url, image_source, largest_candidate
from pawgrab.engine.site_profile import Site, gather_within
from pawgrab.models.brand import BrandLogo
from pawgrab.utils.color import RGBA, to_hex
from pawgrab.utils.text import parse_html

logger = structlog.get_logger()
MAX_IMAGE_BYTES = 2 * 1024 * 1024
_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_INLINE_BYTES = 64 * 1024
_MAX_CANDIDATES = 14
_ACCEPT_IMAGE = "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8,*/*;q=0.5"
_LOGO_WORD = re.compile(r"(?:^|[\s/_.-])logo(?:s?(?:$|[\s/_.-])|[A-Z]|type|mark|\d)|brand[-_]?mark|wordmark", re.I)
_HEADER_WORD = re.compile(r"\b(?:header|navbar|masthead|topbar)\b", re.I)
_INTERFACE_ICON = re.compile(r"(?:^|[_-])(?:cart|basket|menu|hamburger|search|arrow|chevron|caret|close|globe|flag|account)(?:[._-]|\d|$)", re.I)
_HOME_PATH = re.compile(r"^/?(?:[a-z]{2}(?:[-_][a-zA-Z]{2})?/?)?$")


@dataclass(slots=True)
class Candidate:
    url: str
    type: str
    source: str
    confidence: float
    data: bytes | None = None
    background: str | None = None


@dataclass(slots=True)
class Logo:
    info: BrandLogo
    image: Image
    colors: list[tuple[RGBA, float]] = field(default_factory=list)


def is_home_link(site: Site, href: str) -> bool:
    """Whether a link leads to the site's own front page."""
    url = absolute_url(href, site.base)
    if not url.startswith(("http://", "https://")) or not site.is_own(url):
        return False
    parts = urlsplit(url)
    return not parts.query and bool(_HOME_PATH.match(parts.path)) and href.strip()[:1] != "#"


def _declared_background(el) -> str | None:
    """Background named by a color-scheme media query, meant for the scheme the page is shown in."""
    media = (el.get("media") or "").replace(" ", "").lower()
    return "dark" if "scheme:dark" in media else "light" if "scheme:light" in media else None


def _img_url(img, base: str) -> str:
    source = image_source(img) or (img.get("src") or "").strip()
    return source if source.startswith("data:image/") else absolute_url(source, base) if source else ""


def _is_interface_icon(candidate: Candidate) -> bool:
    """Whether a file's name says it is a cart, menu or arrow picture."""
    name = "" if candidate.url.startswith("data:") else re.split(r"[?#]", candidate.url, maxsplit=1)[0].rpartition("/")[2]
    return candidate.source == "header" and bool(_INTERFACE_ICON.search(name)) and not _LOGO_WORD.search(name)


def _marked_as_logo(el) -> bool:
    return any(_LOGO_WORD.search(el.get(name) or "") for name in ("class", "id", "alt", "src", "aria-label", "data-testid"))


def _in_header(el) -> bool:
    return any(a.tag in ("header", "nav") or a.get("role") == "banner" or _HEADER_WORD.search(f"{a.get('class') or ''} {a.get('id') or ''}") for a in el.iterancestors())


def _inline_svg(svg, tree) -> bytes | None:
    """An inline ``<svg>`` as a file of its own, with the shapes it borrows from elsewhere in the page."""
    svg = deepcopy(svg)
    svg.tail = None
    known = {el.get("id") for el in svg.iter() if isinstance(el.tag, str)}
    for use in [el for el in svg.iter("use")][:10]:
        ref = (use.get("href") or use.get("xlink:href") or "").strip()
        if ref.startswith("#") and ref[1:] not in known:
            shapes = tree.xpath("//*[@id=$ref]", ref=ref[1:])
            if not shapes:
                return None
            svg.insert(0, deepcopy(shapes[0]))
            known.add(ref[1:])
    try:
        data = sanitize_svg(svg)
    except (UnsafeImageError, ValueError):
        return None
    return data if len(data) <= _MAX_INLINE_BYTES and re.search(rb"<(?:path|rect|circle|ellipse|polygon|polyline|line|text|image|use)\b", data) else None


def _data_url(data: bytes) -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(data).decode()


def _measured_candidates(site: Site) -> list[Candidate]:
    """Logos the browser saw drawn in the header."""
    found = []
    for logo in site.facts.logos if site.facts else []:
        confidence = 0.9 if logo.get("home") else 0.75
        if logo.get("kind") == "svg":
            svg = parse_html(logo["value"][:100_000])
            node = svg if svg.tag == "svg" else svg.find(".//svg")
            data = _inline_svg(node, site.tree) if node is not None else None
            if data:
                found.append(Candidate(_data_url(data), "logo", "header", confidence, data))
        elif logo.get("kind") == "image":
            found.append(Candidate(absolute_url(logo["value"], site.base), "logo", "header", confidence))
    return found


def _markup_candidates(site: Site) -> list[Candidate]:
    """Logos the HTML points to: pictures in the link to the front page, then others named as a logo."""
    found: list[Candidate] = []
    nodes = [(el, 0.9) for a in site.tree.iter("a") if a.get("href") and is_home_link(site, a.get("href")) for el in a.iter("img", "svg")]
    nodes += [(el, 0.75) for el in site.tree.iter("img", "svg") if (_marked_as_logo(el) or _marked_as_logo(el.getparent())) and _in_header(el)]
    seen = set()
    nodes.sort(key=lambda n: not (_in_header(n[0]) or _marked_as_logo(n[0])))
    for el, confidence in nodes[:20]:
        if el in seen:
            continue
        seen.add(el)
        if not (_in_header(el) or _marked_as_logo(el)):
            if found:
                continue
            confidence -= 0.25
        if el.tag == "svg":
            if data := _inline_svg(el, site.tree):
                found.append(Candidate(_data_url(data), "logo", "header", confidence, data))
        elif url := _img_url(el, site.base):
            found.append(Candidate(url, "logo", "header", confidence))
            picture = next(el.iterancestors("picture"), None)
            for source in picture.iter("source") if picture is not None else ():
                declared, alternative = _declared_background(source), largest_candidate(source.get("srcset") or "")
                if declared and alternative:
                    found.append(Candidate(absolute_url(alternative, site.base), "logo", "header", confidence, background=declared))
    return found[:6]


def icon_candidates(site: Site) -> list[Candidate]:
    """Icons declared in the page head, larger ones first."""
    found = []
    for link in site.tree.iter("link"):
        rel = (link.get("rel") or "").lower()
        if not link.get("href") or "icon" not in rel:
            continue
        sizes = re.findall(r"(\d{1,5})x\d+", (link.get("sizes") or "").lower())
        side = max((int(s) for s in sizes), default=180 if "apple" in rel else 32)
        vector = ".svg" in link.get("href").lower() or "svg" in (link.get("type") or "") or link.get("href").startswith("data:image/svg")
        confidence = 0.6 if "mask" in rel else 0.85 if vector else 0.7 + min(side, 256) / 256 * 0.15
        source = "apple-touch-icon" if "apple" in rel else "mask-icon" if "mask" in rel else "icon"
        found.append(Candidate(absolute_url(link.get("href"), site.base), "icon", source, round(confidence, 2), background=_declared_background(link)))
    found.sort(key=lambda c: -c.confidence)
    return found[:5] or [Candidate(urljoin(site.url, "/favicon.ico"), "icon", "favicon.ico", 0.6)]


async def read_manifest(site: Site) -> dict:
    """The site's web app manifest, or an empty dict."""
    link = next((el for el in site.tree.iter("link") if "manifest" in (el.get("rel") or "").lower().split() and el.get("href")), None)
    if link is None:
        return {}
    site_url = absolute_url(link.get("href"), site.base)
    try:
        manifest = orjson.loads(await fetch_asset(site_url, limit=_MAX_MANIFEST_BYTES, accept="application/manifest+json,application/json", referer=site.url))
    except Exception as exc:
        logger.debug("manifest_failed", url=site_url, error=str(exc))
        return {}
    return {**manifest, "_url": site_url} if isinstance(manifest, dict) else {}


def _manifest_icons(manifest: dict) -> list[Candidate]:
    sized = []
    for icon in manifest.get("icons") or [] if isinstance(manifest.get("icons"), list) else []:
        if isinstance(icon, dict) and isinstance(icon.get("src"), str) and "monochrome" not in str(icon.get("purpose") or ""):
            side = max((int(s) for s in re.findall(r"(\d{1,5})x", str(icon.get("sizes") or ""))), default=0)
            sized.append((side, absolute_url(icon["src"], manifest["_url"])))
    return [Candidate(url, "icon", "manifest", 0.8) for _, url in sorted(sized, reverse=True)[:2]]


def _stated_logos(site: Site, organizations: list[dict]) -> list[Candidate]:
    """Logos named in structured data."""
    found = []
    for node in organizations:
        logos = node.get("logo")
        for logo in logos[:2] if isinstance(logos, list) else [logos]:
            url = (logo.get("url") or logo.get("contentUrl")) if isinstance(logo, dict) else logo
            if isinstance(url, str) and url.strip():
                found.append(Candidate(absolute_url(url, site.base), "logo", "structured data", 0.85))
    for el in site.tree.xpath("//meta[@property='og:logo'][@content]")[:1]:
        found.append(Candidate(absolute_url(el.get("content"), site.base), "logo", "og:logo", 0.8))
    for el in site.tree.xpath("//*[@itemprop='logo'][@src or @content or @href]")[:1]:
        found.append(Candidate(absolute_url(el.get("src") or el.get("content") or el.get("href"), site.base), "logo", "microdata", 0.8))
    return found[:3]


def _measure(candidate: Candidate, data: bytes) -> Logo:
    image = load_image(data)
    colors, background = read_pixels(image)
    if (image.width or 0) == 1 and image.height == 1:
        raise UnsafeImageError("tracking pixel")
    info = BrandLogo(
        url=candidate.url,
        type=candidate.type,
        format=image.format,
        width=image.width,
        height=image.height,
        background=background or candidate.background,
        colors=[to_hex(color) for color, _ in colors],
        source=candidate.source,
        confidence=round(candidate.confidence, 2),
    )
    return Logo(info, image, colors)


async def _load(candidate: Candidate, referer: str) -> Logo:
    data = candidate.data or await fetch_asset(candidate.url, limit=MAX_IMAGE_BYTES, accept=_ACCEPT_IMAGE, referer=referer)
    return await asyncio.to_thread(_measure, candidate, data)


def _rank(logo: Logo) -> tuple:
    info = logo.info
    vector = info.format == "svg"
    small = not vector and max(info.width or 0, info.height or 0) < 48
    return info.type != "logo", -(info.confidence + (0.06 if vector else 0) - (0.3 if small else 0))


async def collect_logos(site: Site, organizations: list[dict], manifest: dict, *, budget: float) -> list[Logo]:
    """Download the site's logo and icon candidates and keep those that really are images, best first."""
    candidates = [c for c in _measured_candidates(site) or _markup_candidates(site) if not _is_interface_icon(c)]
    candidates += _stated_logos(site, organizations) + icon_candidates(site) + _manifest_icons(manifest)
    unique = list({c.url: c for c in reversed(candidates) if c.url}.values())[::-1][:_MAX_CANDIDATES]
    logos: dict[bytes, Logo] = {}
    loaded = await gather_within([_load(c, site.url) for c in unique], budget)
    if missed := sum(logo is None for c, logo in zip(unique, loaded, strict=True) if c.type == "logo"):
        site.warnings.append(f"{missed} logo {'image' if missed == 1 else 'images'} could not be read")
    for logo in loaded:
        if logo is not None:
            logos.setdefault(logo.image.data, logo)
    return sorted(logos.values(), key=_rank)


def pick_logo(logos: list[Logo], *, kind: str | None = None, background: str = "light") -> Logo | None:
    """The best image of a kind for a background, or the best of the rest when none suits it."""
    wanted = [logo for logo in logos if kind in (None, logo.info.type)]
    suited = (background, "any", None)
    return min(wanted, key=lambda logo: (logo.info.background not in suited, *_rank(logo)), default=None)
