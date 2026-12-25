from __future__ import annotations

import json
import re
from collections.abc import Iterator
from html import unescape
from itertools import islice

_MAX_SCRIPT_CHARS = 8_000_000
_MAX_NODES = 300_000
_MAX_DECODES = 3_000
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_UNDEFINED = re.compile(r"(?<=[:,\[])\s*undefined\b")
_ASSIGNMENT = re.compile(r"(?:\b(?:window|self|globalThis)\s*\.\s*|\b(?:var|let|const)\s+)[\w$]{3,60}\s*=\s*(?=\{\s*[\"}]|\[\s*[\[\]{\"\dtfn-]|JSON\.parse\(\s*\")")
_FLIGHT = re.compile(r"self\.__next_f\.push\(\s*(?=\[)")
_FLIGHT_ROW = re.compile(r"^[0-9a-f]+:(?=[\[{])", re.M)
_decoder = json.JSONDecoder(strict=False)


def decode_at(text: str, start: int) -> object | None:
    """The JSON value that starts at an offset, ignoring what follows it."""
    try:
        return _decoder.raw_decode(text, start)[0]
    except (ValueError, RecursionError):
        return None


def load_json(text: str) -> object | None:
    """Parse JSON as pages really write it: in comments or CDATA, escaped, or with trailing commas."""
    text = re.sub(r"^\s*(?:<!--|//\s*<!\[CDATA\[|/\*\s*<!\[CDATA\[\s*\*/|<!\[CDATA\[)", "", text[:_MAX_SCRIPT_CHARS]).strip()
    for attempt in (lambda: text, lambda: _TRAILING_COMMA.sub(r"\1", text), lambda: _TRAILING_COMMA.sub(r"\1", unescape(text))):
        if (data := decode_at(attempt(), 0)) is not None:
            return data
    return None


def _assigned(text: str) -> Iterator[object]:
    """Values a script assigns to globals, as object literals or through ``JSON.parse``."""
    position = 0
    for _ in range(_MAX_DECODES):
        if not (match := _ASSIGNMENT.search(text, position)):
            return
        position = match.end()
        parsed = text.startswith("JSON.parse(", position)
        try:
            value, end = _decoder.raw_decode(text, position + len("JSON.parse(") if parsed else position)
        except (ValueError, RecursionError):
            continue
        position = end
        yield load_json(value) if parsed and isinstance(value, str) else value


def page_state(tree) -> list[object]:
    """JSON a page embeds for its own scripts: data islands, assigned globals and streamed component rows."""
    found: list[object] = []
    flight: list[str] = []
    budget = _MAX_SCRIPT_CHARS
    for script in tree.iter("script"):
        text = script.text or ""
        kind = (script.get("type") or "").strip().lower()
        if not text or kind == "application/ld+json" or len(text) > budget:
            continue
        budget -= len(text)
        if kind.endswith("json"):
            found.append(load_json(text))
        elif kind in ("", "module", "text/javascript", "application/javascript"):
            for match in islice(_FLIGHT.finditer(text), _MAX_DECODES):
                row = decode_at(text, match.end())
                if isinstance(row, list) and len(row) > 1 and isinstance(row[1], str):
                    flight.append(row[1])
            if "undefined" in text:
                text = _UNDEFINED.sub("null", text)
            found.extend(_assigned(text))
    streamed = "".join(flight)
    found.extend(decode_at(streamed, match.end()) for match in islice(_FLIGHT_ROW.finditer(streamed), _MAX_DECODES))
    return [value for value in found if isinstance(value, (dict, list))]


def walk_dicts(values: list[object]) -> Iterator[dict]:
    """Every object inside the values, outermost first, up to a node limit."""
    level = list(values)
    remaining = _MAX_NODES
    while level:
        following: list[object] = []
        for value in level:
            remaining -= 1
            if remaining < 0:
                return
            if isinstance(value, dict):
                yield value
                following.extend(v for v in value.values() if isinstance(v, (dict, list)))
            else:
                following.extend(v for v in value if isinstance(v, (dict, list)))
        level = following
