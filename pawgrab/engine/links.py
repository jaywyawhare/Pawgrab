from __future__ import annotations

import re
from urllib.parse import urljoin

_LAZY_SOURCES = ("data-src", "data-lazy-src", "data-original", "data-lazy", "data-original-src", "data-url")
_SOURCE_SETS = ("data-srcset", "data-lazy-srcset", "srcset")
_PLACEHOLDER = re.compile(
    r"(?:^|[/_.-])(?:blank|spacer|placeholder|transparent|pixel|1x1|lazy[-_]?load(?:er)?|loading|gr[ae]y)(?:[-_.][\w-]{1,30})?\.(?:gif|png|svg|jpe?g|webp)\b", re.I
)
_CANDIDATE = re.compile(r"\s*([^\s,]\S*[^\s,])(?:\s+([\d.]+)[wx])?\s*(?:,|$)")


def absolute_url(url: str, base_url: str) -> str:
    """Join *url* to *base_url*, leaving it as written when either cannot be parsed."""
    url = re.sub(r"[\t\r\n]", "", url).strip()
    if not base_url or not url:
        return url
    try:
        return urljoin(base_url, url)
    except ValueError:
        return url


def largest_candidate(srcset: str) -> str:
    """The highest-resolution URL in a ``srcset``."""
    best, best_size = "", -1.0
    for match in _CANDIDATE.finditer(srcset[:20_000]):
        size = float(match[2]) if match[2] and match[2].count(".") <= 1 and match[2] != "." else 1.0
        if size > best_size and not match[1].startswith("data:"):
            best, best_size = match[1], size
    return best


def _usable(src: str | None) -> str:
    src = (src or "").strip()
    return "" if src.lower().startswith(("data:", "about:", "blob:", "javascript:")) else src


def image_source(img) -> str:
    """Address of the picture an ``<img>`` ends up showing, looking past lazy-load placeholders."""
    src = _usable(img.get("src"))
    if src and not _PLACEHOLDER.search(src):
        return src
    for name in _LAZY_SOURCES:
        if lazy := _usable(img.get(name)):
            return lazy
    picture = next(img.iterancestors("picture"), None)
    for node in (img, *(picture.iterdescendants("source") if picture is not None else ())):
        for name in _SOURCE_SETS:
            if candidate := largest_candidate(node.get(name) or ""):
                return candidate
    if src:
        return src
    holder = img if picture is None else picture
    following = holder.getnext()
    if following is not None and following.tag == "noscript" and not (holder.tail or "").strip():
        fallback = following.find(".//img")
        if fallback is not None:
            return _usable(fallback.get("src")) or _usable(fallback.get("data-src"))
    return ""


def is_tracking_pixel(img) -> bool:
    return img.get("width") in ("0", "1") and img.get("height") in ("0", "1")


def page_base(tree, url: str) -> str:
    """Base address for relative URLs, honouring ``<base href>``."""
    base = next(tree.iter("base"), None)
    href = (base.get("href") or "").strip() if base is not None else ""
    return absolute_url(href, url) if href else url


def make_absolute(tree, base_url: str) -> None:
    """Rewrite link and image addresses in place, except in-page ``#fragment`` links."""
    for el in tree.iter("a", "img"):
        if el.tag == "img":
            if src := image_source(el):
                el.set("src", absolute_url(src, base_url))
        elif (href := (el.get("href") or "").strip()) and not href.startswith("#"):
            el.set("href", absolute_url(href, base_url))
