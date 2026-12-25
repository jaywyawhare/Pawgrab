from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

_MAX_LEAVES = 200
_MAX_PAGE_CHARS = 300_000
_MAX_SOURCES = 5
_MARKUP_RE = re.compile(r"[*_`\\]+")
_DIGIT_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3})")


def _plain(text: str) -> str:
    """Text in a form that survives differences in markup, case, spacing and digit grouping."""
    return " ".join(_DIGIT_COMMA_RE.sub("", _MARKUP_RE.sub("", text)).casefold().split())


def _leaves(value: Any) -> Iterator[str]:
    """Scalars inside a value that are distinctive enough to look for on a page."""
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif isinstance(value, str) and len(text := _plain(value)) >= 3:
        yield text
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) >= 10:
        yield str(int(value) if float(value).is_integer() else value)


def _contains(page: str, leaf: str) -> bool:
    return leaf in page and re.search(rf"(?<!\w){re.escape(leaf)}(?!\w)", page) is not None


def _pages_with(value: Any, pages: dict[str, str]) -> list[str]:
    """The fewest pages that together show the most of a value."""
    leaves = set(list(_leaves(value))[:_MAX_LEAVES])
    shown = {url: {leaf for leaf in leaves if _contains(page, leaf)} for url, page in pages.items()}
    chosen = []
    while len(chosen) < _MAX_SOURCES and leaves:
        best = max(shown, key=lambda url: len(shown[url] & leaves), default=None)
        if best is None or not shown[best] & leaves:
            break
        chosen.append(best)
        leaves -= shown[best]
    return chosen


def field_sources(data: dict[str, Any], pages: dict[str, str], claimed: Any = None) -> dict[str, list[str]]:
    """Pages that each top-level field of an answer came from.

    @param pages dict - text of every page read, by URL
    @param claimed dict - the model's own attribution; used where the text cannot settle it, and only for pages read
    """
    plain = {url: _plain(text[:_MAX_PAGE_CHARS]) for url, text in pages.items()}
    known = {url.split("#")[0].rstrip("/"): url for url in pages}
    found = {}
    for field, value in data.items():
        if value in (None, "", [], {}):
            continue
        named = claimed.get(field) if isinstance(claimed, dict) else None
        named = [known[bare] for u in (named if isinstance(named, list) else [named]) if (bare := str(u).split("#")[0].rstrip("/")) in known]
        urls = _pages_with(value, {u: plain[u] for u in named}) or _pages_with(value, plain) or named[:_MAX_SOURCES]
        if urls:
            found[field] = urls
    return found
