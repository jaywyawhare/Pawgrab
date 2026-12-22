from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import Iterator
from typing import NamedTuple

from bs4 import BeautifulSoup, NavigableString, Tag

from pawgrab.engine.markdown import HEADING_TAGS
from pawgrab.engine.ranking import bm25_scores
from pawgrab.utils.text import element_text, make_soup, tokenize

_BOILERPLATE_TAGS = ("nav", "footer", "aside", "header", "form", "noscript")
_BOILERPLATE_PATTERNS = re.compile(
    r"\b(sidebar|footer|header|nav|menu|breadcrumb|widget|banner|advert|cookie|"
    r"social|share|comment|related|popup|modal|overlay|newsletter|signup|"
    r"pagination|pager|copyright|disclaimer|masthead|topbar|toolbar)\b",
    re.IGNORECASE,
)
_CONTAINERS = ("div", "section", "article", "table")
_MEDIA = ("img", "picture", "video", "audio", "iframe")
_HEADINGS = tuple(HEADING_TAGS)


def _text_length(element: Tag) -> int:
    return len(element.get_text(strip=True))


class _Size(NamedTuple):
    html: int
    text: int
    links: int


def _sizes(soup: BeautifulSoup) -> dict[int, _Size]:
    """Markup, text and link-text length of every element, by ``id``, children included."""
    totals: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])
    sizes: dict[int, _Size] = {}
    for node in reversed(list(soup.descendants)):
        if isinstance(node, Tag):
            markup, text, links = totals.pop(id(node), (0, 0, 0))
            markup += 2 * len(node.name) + 5 + sum(len(name) + len(value if isinstance(value, str) else " ".join(value)) + 4 for name, value in node.attrs.items())
            links = text if node.name == "a" else links
            sizes[id(node)] = _Size(markup, text, links)
        else:
            markup, text, links = len(node), len(node.strip()) if type(node) is NavigableString else 0, 0
        total = totals[id(node.parent)]
        total[0] += markup
        total[1] += text
        total[2] += links
    return sizes


class PruningContentFilter:
    def __init__(
        self,
        text_density_threshold: float = 0.1,
        link_density_threshold: float = 0.6,
    ):
        self.text_density_threshold = text_density_threshold
        self.link_density_threshold = link_density_threshold

    def filter_html(self, html: str) -> str:
        """Return HTML with boilerplate elements removed."""
        if not html or not html.strip():
            return html
        soup = make_soup(html)
        most = _text_length(soup) / 2
        for el in soup.find_all(True):
            if el.parent is not None and self._named_like_boilerplate(el) and _text_length(el) <= most:
                el.decompose()
        sizes = _sizes(soup)
        for el in soup.find_all(_CONTAINERS):
            if el.parent is None:
                continue
            size = sizes[id(el)]
            sparse = size.text < self.text_density_threshold * size.html
            if (sparse or size.links > self.link_density_threshold * size.text) and not el.find(_MEDIA):
                el.decompose()
        return str(soup)

    @staticmethod
    def _named_like_boilerplate(el: Tag) -> bool:
        if el.name in _BOILERPLATE_TAGS:
            return el.name != "header" or not el.find(_HEADINGS)
        names = " ".join((*(el.get("class") or ()), el.get("id") or ""))
        return bool(_BOILERPLATE_PATTERNS.search(names)) and el.name not in _HEADINGS and not el.find_parent(("pre", "code"))


_BLOCKS = ("p", "pre", "blockquote", "table", "li", "dl", "figure", *_HEADINGS)
_NOT_ATOMIC = ("table", *_HEADINGS)
_MIN_BLOCK_CHARS = 20
_MAX_NESTING = 100


def _blocks(element: Tag, depth: int = 0) -> Iterator[Tag]:
    """Split into paragraphs, list items, tables and the like, each piece of text in exactly one of them."""
    if depth > _MAX_NESTING or (element.name in _BLOCKS and not element.find(_NOT_ATOMIC)):
        yield element
        return
    loose: list = []
    for child in [*element.children, None]:
        nested = isinstance(child, Tag) and (child.name in _BLOCKS or child.find(_BLOCKS) or child.name in _CONTAINERS)
        if child is not None and not nested:
            loose.append(child)
            continue
        if any(isinstance(node, Tag) or node.strip() for node in loose if type(node) is NavigableString or isinstance(node, Tag)):
            paragraph = Tag(name="p")
            paragraph.extend(copy.copy(node) for node in loose)
            yield paragraph
        loose = []
        if nested:
            yield from _blocks(child, depth + 1)


class BM25ContentFilter:
    def __init__(
        self,
        query: str,
        top_k: int = 10,
        similarity_threshold: float = 0.05,
    ):
        self.query = query
        self.top_k = top_k
        self.similarity_threshold = similarity_threshold

    def filter_html(self, html: str) -> str:
        """Return HTML containing only query-relevant content blocks."""
        if not tokenize(self.query) or not html or not html.strip():
            return html
        blocks: list[Tag] = []
        texts: list[str] = []
        for block in _blocks(make_soup(html)):
            text = element_text(block)
            if len(text) > _MIN_BLOCK_CHARS:
                blocks.append(block)
                texts.append(text)
        scores = bm25_scores(self.query, texts)
        best = max(scores, default=0.0)
        if best <= 0:
            return html
        ranked = sorted((i for i, score in enumerate(scores) if score > 0 and score >= self.similarity_threshold * best), key=lambda i: -scores[i])
        kept = [blocks[i] for i in sorted(ranked[: self.top_k])]

        output = BeautifulSoup("<div></div>", "html.parser")
        container = output.div
        open_list, source_list = None, None
        for block in kept:
            if block.name != "li":
                open_list = source_list = None
                container.append(copy.copy(block))
                continue
            if open_list is None or block.parent is not source_list:
                source_list = block.parent
                open_list = output.new_tag(source_list.name if source_list is not None and source_list.name == "ol" else "ul")
                container.append(open_list)
            open_list.append(copy.copy(block))
        return str(container)
