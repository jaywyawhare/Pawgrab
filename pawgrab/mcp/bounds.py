from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

MAX_CHARS = 50_000
_SHORT = 500
_PAGE_PARTS = ("metadata", "document")


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, indent=2))


def _cut(value: Any, chars: int, items: int) -> Any:
    """Copy a value with its strings and lists cut to a length, each saying how much was there."""
    if isinstance(value, str):
        return value if len(value) <= chars else f"{value[:chars]}... [{chars} of {len(value)} characters shown]"
    if isinstance(value, list):
        kept = [_cut(item, chars, items) for item in value[:items]]
        return kept if len(value) <= items else [*kept, f"[{items} of {len(value)} items shown]"]
    if isinstance(value, dict):
        return {key: _cut(item, chars, items) for key, item in value.items()}
    return value


def _largest(top: int, fits: Callable[[int], bool]) -> int:
    """The largest number up to top that fits, or 0."""
    low = 0
    while low < top:
        middle = (low + top + 1) // 2
        low, top = (middle, top) if fits(middle) else (low, middle - 1)
    return low


def _set_fields(page: Any) -> Any:
    """A response or page of results without the fields that were not asked for or found."""
    if not isinstance(page, dict):
        return page
    return {key: _set_fields(value) if key in _PAGE_PARTS else value for key, value in page.items() if value is not None}


def bounded(body: dict[str, Any], limit: int = MAX_CHARS) -> dict[str, Any]:
    """Drop the empty fields of an API response and shorten its longest lists and texts until it fits in limit characters of JSON."""
    body = _set_fields(body)
    if isinstance(body.get("results"), list):
        body["results"] = [_set_fields(page) for page in body["results"]]
    if _size(body) <= limit:
        return body
    limit -= 100
    body = {**body, "truncated": True}
    items = _largest(limit, lambda n: _size(_cut(body, _SHORT, n)) <= limit // 2)
    chars = _largest(limit, lambda n: _size(_cut(body, n, items)) <= limit)
    shortened = _cut(body, chars, items)
    if _size(shortened) > limit:
        return {"error": f"the response does not fit in {limit} characters; ask for less", "code": "response_too_large"}
    return shortened
