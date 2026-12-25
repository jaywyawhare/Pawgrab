from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Iterator
from itertools import islice
from typing import Any

from lxml import etree

from pawgrab.engine.cleaner import _first_xpath
from pawgrab.engine.links import absolute_url
from pawgrab.models.page_outputs import PageDetails, PageHeading
from pawgrab.utils.text import inline_text

_MAX_HEADINGS = 1000
_MAX_ITEMS = 200
_MAX_DEPTH = 30
_MAX_HEADING_CHARS = 1000
_MAX_MICRODATA_CHARS = 1_000_000
_PROPERTY_COST = 50
_GRAPH_PREFIXES = ("article:", "book:", "music:", "product:", "profile:", "video:")
_URL_ATTRIBUTES = {"a": "href", "area": "href", "link": "href", "img": "src", "audio": "src", "video": "src", "source": "src", "iframe": "src", "embed": "src", "object": "data"}
_VALUE_ATTRIBUTES = {"meta": "content", "data": "value", "meter": "value", "time": "datetime"}
_JSON_OPENING = re.compile(r"<!--|(?://|/\*)?\s*<!\[CDATA\[(?:\s*\*/)?")


def _social_tags(tree) -> tuple[dict, dict]:
    graph: dict[str, Any] = {}
    twitter: dict[str, Any] = {}
    for meta in tree.iter("meta"):
        name = (meta.get("property") or meta.get("name") or "").strip()
        content = (meta.get("content") or "").strip()
        lower = name.lower()
        if not content:
            continue
        if lower.startswith("og:"):
            tags, key = graph, lower[3:]
        elif lower.startswith("twitter:"):
            tags, key = twitter, lower[8:]
        elif lower.startswith(_GRAPH_PREFIXES):
            tags, key = graph, lower
        else:
            continue
        known = tags.get(key)
        if known is None:
            tags[key] = content
        elif isinstance(known, list):
            known.append(content)
        elif known != content:
            tags[key] = [known, content]
    return graph, twitter


def _link_with_rel(tree, *wanted: str) -> Iterator:
    for link in tree.iter("link"):
        if (link.get("href") or "").strip() and set((link.get("rel") or "").lower().split()) & set(wanted):
            yield link


def _favicon(tree, base: str) -> str | None:
    """The declared icon with the most detail, scalable ones first."""

    def detail(link) -> float:
        if "svg" in (link.get("type") or "") or (link.get("sizes") or "").lower() == "any":
            return math.inf
        return max((int(size) for size in re.findall(r"(?<!\d)(\d{1,6})x\d", (link.get("sizes") or "").lower())), default=0)

    icons = list(_link_with_rel(tree, "icon")) or list(_link_with_rel(tree, "apple-touch-icon", "apple-touch-icon-precomposed"))
    return absolute_url(max(icons, key=detail).get("href"), base) if icons else None


def _plain(value: Any, depth: int = 0) -> Any:
    """Decoded JSON made safe to encode again: finite numbers, valid text, bounded depth."""
    if depth > _MAX_DEPTH:
        return None
    if isinstance(value, dict):
        return {_plain(key): _plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item, depth + 1) for item in value]
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, int) and value.bit_length() > 63:
        return str(value)
    return value


def _unwrap_json(text: str) -> str:
    """Script text without the comment or CDATA markers some pages put around it."""
    text = text.strip()
    if opening := _JSON_OPENING.match(text):
        text = text[opening.end() :]
    text = text.removesuffix(";").rstrip()
    if text.endswith("-->"):
        return text[:-3]
    inner = text.removesuffix("*/").rstrip()
    return inner[:-3].rstrip().removesuffix("//").removesuffix("/*") if inner.endswith("]]>") else text


def _json_ld(tree) -> list[Any]:
    blocks = []
    for script in tree.iter("script"):
        if (script.get("type") or "").split(";")[0].strip().lower() != "application/ld+json" or not script.text:
            continue
        try:
            blocks.append(_plain(json.loads(_unwrap_json(script.text), strict=False)))
        except (ValueError, RecursionError):
            continue
        if len(blocks) >= _MAX_ITEMS:
            break
    return blocks


def _item_value(el, base: str) -> str:
    tag = el.tag
    if tag in _URL_ATTRIBUTES:
        address = el.get(_URL_ATTRIBUTES[tag])
        return absolute_url(address, base) if address else inline_text(el)
    attribute = _VALUE_ATTRIBUTES.get(tag, "content")
    return el.get(attribute).strip() if el.get(attribute) is not None else inline_text(el)


class _MicrodataReader:
    def __init__(self, base: str, deadline: float):
        self.base = base
        self.deadline = deadline
        self.left = _MAX_MICRODATA_CHARS

    def item(self, scope, depth: int = 0) -> dict[str, Any]:
        """One item with its properties, up to the size limit shared by the whole page."""
        properties: dict[str, list] = {}
        stack = list(scope.iterchildren(reversed=True))
        while stack and self.left > 0 and time.monotonic() < self.deadline:
            el = stack.pop()
            if not isinstance(el.tag, str):
                continue
            nested = "itemscope" in el.attrib
            if names := (el.get("itemprop") or "").split():
                before = self.left
                value = self.item(el, depth + 1) if nested and depth < _MAX_DEPTH else _item_value(el, self.base)
                cost = before - self.left if isinstance(value, dict) else len(value)
                self.left = before
                for i, name in enumerate(names):
                    price = cost + len(name) + _PROPERTY_COST
                    already_read = i == 0 and isinstance(value, dict)
                    if price > self.left and not already_read:
                        self.left = 0
                        break
                    self.left = max(0, self.left - price)
                    properties.setdefault(name, []).append(value)
            if not nested:
                stack.extend(el.iterchildren(reversed=True))
        found = {"type": scope.get("itemtype"), "id": scope.get("itemid"), "properties": {name: values[0] if len(values) == 1 else values for name, values in properties.items()}}
        return {key: value for key, value in found.items() if value is not None}


def _top_scopes(tree) -> Iterator:
    """Microdata items that are not a property of an item around them."""
    inside = set()
    for el in tree.iter(etree.Element):
        nested = el.getparent() in inside
        is_scope = "itemscope" in el.attrib
        if nested or is_scope:
            inside.add(el)
        if is_scope and not (nested and "itemprop" in el.attrib):
            yield el


def _microdata(tree, base: str, deadline: float) -> list[dict[str, Any]]:
    reader = _MicrodataReader(base, deadline)
    return [reader.item(scope) for scope in islice(_top_scopes(tree), _MAX_ITEMS) if reader.left > 0]


def _headings(tree, deadline: float) -> list[PageHeading]:
    headings: list[PageHeading] = []
    for el in tree.iter("h1", "h2", "h3", "h4", "h5", "h6"):
        if text := inline_text(el)[:_MAX_HEADING_CHARS]:
            headings.append(PageHeading(level=int(el.tag[1]), text=text, id=el.get("id") or None))
        if len(headings) >= _MAX_HEADINGS or time.monotonic() >= deadline:
            break
    return headings


def read_details(tree, base: str, deadline: float = math.inf) -> PageDetails:
    """Metadata a page declares about itself.
    @param base str - address that relative URLs resolve against
    @param deadline float - monotonic time to stop reading headings and microdata
    """
    graph, twitter = _social_tags(tree)

    def named(name: str) -> str | None:
        return _first_xpath(tree, (f'//meta[translate(@name, "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")="{name}"]/@content',)) or None

    canonical = next(_link_with_rel(tree, "canonical"), None)
    return PageDetails(
        title=" ".join(_first_xpath(tree, ("//head//title/text()", "//title[not(ancestor::svg)]/text()")).split()) or None,
        description=named("description"),
        language=_first_xpath(tree, ("//html/@lang",)) or None,
        canonical=absolute_url(canonical.get("href"), base) if canonical is not None else None,
        favicon=_favicon(tree, base),
        robots=named("robots"),
        keywords=named("keywords"),
        open_graph=graph,
        twitter=twitter,
        headings=_headings(tree, deadline),
        json_ld=_json_ld(tree),
        microdata=_microdata(tree, base, deadline),
    )
