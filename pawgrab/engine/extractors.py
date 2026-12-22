from __future__ import annotations

import math
import re
from typing import Any

import regex
from bs4 import BeautifulSoup, Tag
from lxml import etree

from pawgrab.utils.text import element_lines, element_text, make_soup, parse_document

_MAX_PATTERN_LEN = 2000


def _safe_finditer(pattern: str, text: str, timeout: int) -> list[regex.Match]:
    """All matches, or none when the pattern is invalid or runs past *timeout* seconds."""
    try:
        return list(regex.finditer(pattern, text, regex.MULTILINE | regex.DOTALL, timeout=timeout))
    except (TimeoutError, regex.error):
        return []


def _safe_findall(pattern: str, text: str, timeout: int) -> list:
    """``findall`` counterpart of _safe_finditer."""
    try:
        return regex.findall(pattern, text, regex.MULTILINE | regex.DOTALL, timeout=timeout)
    except (TimeoutError, regex.error):
        return []


def _check_pattern(pattern: str, label: str) -> None:
    if len(pattern) > _MAX_PATTERN_LEN:
        raise ValueError(f"Regex {label} exceeds {_MAX_PATTERN_LEN} chars")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex {label}: {exc}") from exc


class BaseExtractor:
    def extract(self, html: str) -> list[dict[str, Any]]:
        raise NotImplementedError


class CSSExtractor(BaseExtractor):
    def __init__(self, selectors: dict[str, Any]):
        self.selectors = selectors

    def extract(self, html: str) -> list[dict[str, Any]]:
        soup = make_soup(html)
        if "container" in self.selectors and "fields" in self.selectors:
            return self._extract_repeated(soup)
        return [self._extract_fields(soup, self.selectors)]

    def _extract_repeated(self, soup: BeautifulSoup) -> list[dict[str, Any]]:
        containers = soup.select(self.selectors["container"])
        fields = self.selectors["fields"]
        results = []
        for container in containers:
            row = self._extract_fields(container, fields)
            if any(v is not None for v in row.values()):
                results.append(row)
        return results

    def _extract_fields(self, element: BeautifulSoup | Tag, fields: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, field in fields.items():
            options = field if isinstance(field, dict) else {"selector": field}
            attr = options.get("attribute")
            els = element.select(options.get("selector", ""))
            if options.get("all", False):
                result[name] = [self._get_value(el, attr) for el in els]
            else:
                result[name] = self._get_value(els[0], attr) if els else None
        return result

    @staticmethod
    def _get_value(el: Tag, attribute: str | None = None) -> str | None:
        if attribute:
            return el.get(attribute)
        return element_text(el)


class XPathExtractor(BaseExtractor):
    def __init__(self, xpath_queries: dict[str, str]):
        self.xpath_queries = xpath_queries

    def extract(self, html: str) -> list[dict[str, Any]]:
        try:
            tree = parse_document(html)
        except Exception:
            return [{}]
        result: dict[str, Any] = {}
        for name, xpath in self.xpath_queries.items():
            try:
                matches = tree.xpath(xpath)
                if not isinstance(matches, list):
                    result[name] = self._scalar(matches)
                elif not matches:
                    result[name] = None
                elif len(matches) == 1:
                    result[name] = self._node_to_text(matches[0])
                else:
                    result[name] = [self._node_to_text(m) for m in matches]
            except etree.XPathError:
                result[name] = None
        return [result]

    @staticmethod
    def _node_to_text(node: Any) -> str:
        if hasattr(node, "xpath"):
            return str(node.xpath("string()")).strip()
        return str(node)

    @staticmethod
    def _scalar(value: str | float | bool) -> str | float | bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        return str(value).strip() or None


class RegexExtractor(BaseExtractor):
    _REGEX_TIMEOUT = 5

    def __init__(self, patterns: dict[str, str] | str):
        for name, pattern in patterns.items() if isinstance(patterns, dict) else [(None, patterns)]:
            _check_pattern(pattern, "pattern" if name is None else f"for '{name}'")
        self.patterns = patterns

    def extract(self, html: str) -> list[dict[str, Any]]:
        text = element_lines(make_soup(html))
        if isinstance(self.patterns, str):
            return self._extract_single_pattern(text, self.patterns)
        result: dict[str, Any] = {}
        for name, pattern in self.patterns.items():
            matches = _safe_findall(pattern, text, self._REGEX_TIMEOUT)
            if not matches:
                result[name] = None
            elif len(matches) == 1:
                result[name] = matches[0]
            else:
                result[name] = matches
        return [result]

    def _extract_single_pattern(self, text: str, pattern: str) -> list[dict[str, Any]]:
        results = []
        for m in _safe_finditer(pattern, text, self._REGEX_TIMEOUT):
            if m.groupdict():
                results.append(m.groupdict())
            elif m.groups():
                results.append({"match": m.groups()})
            else:
                results.append({"match": m.group(0)})
        return results or [{}]


def get_extractor(
    strategy: str,
    *,
    selectors: dict[str, Any] | None = None,
    xpath_queries: dict[str, str] | None = None,
    patterns: dict[str, str] | str | None = None,
) -> BaseExtractor:
    match strategy:
        case "css":
            if not selectors:
                raise ValueError("CSS strategy requires 'selectors' config")
            return CSSExtractor(selectors)
        case "xpath":
            if not xpath_queries:
                raise ValueError("XPath strategy requires 'xpath_queries' config")
            return XPathExtractor(xpath_queries)
        case "regex":
            if not patterns:
                raise ValueError("Regex strategy requires 'patterns' config")
            return RegexExtractor(patterns)
        case _:
            raise ValueError(f"Unknown extraction strategy: {strategy}")
