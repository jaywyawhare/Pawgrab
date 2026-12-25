from __future__ import annotations

import re
import time
from typing import Any

from pawgrab.engine.links import absolute_url
from pawgrab.models.page_outputs import ParseRule
from pawgrab.utils.text import element_text, make_soup

_BUDGET_S = 10.0
_MAX_VALUES = 20_000
_MAX_CHARS = 10_000_000
_ADDRESSES = frozenset({"href", "src", "action", "poster", "formaction", "cite"})
_NUMBER = re.compile(
    r"(?P<sign>[-\u2212]\s?)?(?P<currency>[$\u00a3\u20ac\u00a5\u20b9]\s?)?"
    r"(?:(?P<lakh>\d{1,2}(?:,\d\d){1,6},\d{3})(?!\d)|"
    r"(?P<grouped>\d{1,3}(?P<sep>[ \u00a0\u202f',.])\d{3}(?:(?P=sep)\d{3}){0,6})(?!\d)|(?P<whole>\d{1,30}))?(?:(?P<point>[.,])(?P<fraction>\d{1,30}))?"
)
_TRUE = frozenset({"true", "yes", "y", "1", "on"})
_FALSE = frozenset({"false", "no", "n", "0", "off"})


def parse_number(text: str) -> float | int | None:
    """First number in a text, reading both 1,234.56 and 1.234,56."""
    text = text[:10_000]
    match = next((m for m in _NUMBER.finditer(text) if m["lakh"] or m["grouped"] or m["whole"] or (m["fraction"] and not text[: m.start()][-1:].isalnum())), None)
    if match is None:
        return None
    whole, fraction = match["whole"] or (match["lakh"] or "").replace(",", ""), match["fraction"] or ""
    if match["grouped"]:
        separator = match["sep"]
        is_decimal = separator == "." or (separator == "," and match["grouped"][0] == "0")
        if is_decimal and match["grouped"].count(separator) == 1 and not fraction:
            whole, fraction = match["grouped"].split(separator)
        else:
            whole = match["grouped"].replace(separator, "")
    negative = bool(match["sign"]) and not text[: match.start()][-1:].isalnum()
    value = float(f"{whole or 0}.{fraction}") if fraction else int(whole)
    if isinstance(value, int) and value.bit_length() > 53:
        value = float(value)
    return -value if negative else value


def _cast(value: str, kind: str | None, base: str) -> Any:
    match kind:
        case "number":
            return parse_number(value)
        case "integer":
            number = parse_number(value)
            return int(number) if number is not None else None
        case "boolean":
            word = value.strip().lower()
            return True if word in _TRUE else False if word in _FALSE else None
        case "url":
            return absolute_url(value, base) or None
    return value


class _Reader:
    def __init__(self, base: str):
        self.base = base
        self.deadline = time.monotonic() + _BUDGET_S
        self.values = 0
        self.chars = 0
        self.warnings: dict[str, None] = {}

    def _exhausted(self) -> bool:
        if self.values < _MAX_VALUES and self.chars < _MAX_CHARS and time.monotonic() < self.deadline:
            return False
        self.warnings["parse_rules stopped early: too many matches, too much text or too slow; the remaining fields are empty"] = None
        return True

    def read(self, scope, rules: dict[str, ParseRule], path: str = "") -> dict[str, Any]:
        """Values of *rules* inside *scope*, by name."""
        return {name: self._field(scope, rule, f"{path}{name}") for name, rule in rules.items()}

    def _field(self, scope, rule: ParseRule, path: str) -> Any:
        if self._exhausted():
            return [] if rule.multiple else None
        found = scope.select(rule.selector, limit=0 if rule.multiple else 1) if rule.selector else [scope]
        if not rule.multiple:
            return self._value(found[0], rule, path) if found else None
        values = []
        for el in found:
            if self._exhausted():
                break
            if (value := self._value(el, rule, path)) is not None:
                values.append(value)
        return values

    def _value(self, el, rule: ParseRule, path: str) -> Any:
        self.values += 1
        if rule.rules:
            return self.read(el, rule.rules, f"{path}.")
        if rule.type == "html":
            markup = str(el)
            self.chars += len(markup)
            return markup
        if rule.attribute:
            raw = el.get(rule.attribute.lower(), el.get(rule.attribute))
            if rule.type == "boolean" and (raw is None or raw in ("", rule.attribute.lower())):
                return raw is not None
            if raw is None:
                return None
            raw = " ".join(raw) if isinstance(raw, list) else str(raw)
            kind = "url" if rule.type is None and rule.attribute.lower() in _ADDRESSES else rule.type
        else:
            raw, kind = element_text(el), rule.type
        self.chars += len(raw)
        value = _cast(raw, kind, self.base)
        if value is None and raw:
            self.warnings[f"parse_rules '{path}' matched text that is not a {kind}"] = None
        return value


def apply_rules(html: str, rules: dict[str, ParseRule], base: str) -> tuple[dict[str, Any], list[str]]:
    """Read named fields out of a page.
    @return tuple - values by name, and warnings
    """
    reader = _Reader(base)
    values = reader.read(make_soup(html), rules)
    return values, list(reader.warnings)
