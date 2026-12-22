from __future__ import annotations

import re
import time
from collections import OrderedDict
from urllib.parse import urlparse

_SPA_INDICATORS = [
    re.compile(r'<div\s+id=["\'](?:root|app|__next|__nuxt|__svelte)["\']>\s*</div>', re.IGNORECASE),
    re.compile(r"<noscript>.*?enable javascript", re.IGNORECASE | re.DOTALL),
    re.compile(r"you need to enable javascript to run this app", re.IGNORECASE),
    re.compile(r"please enable javascript", re.IGNORECASE),
    re.compile(r"this page requires javascript", re.IGNORECASE),
]
_FRAMEWORK_INDICATORS = [
    re.compile(r"__NEXT_DATA__", re.IGNORECASE),
    re.compile(r"window\.__NUXT__", re.IGNORECASE),
    re.compile(r'<div\s+id=["\']gatsby-', re.IGNORECASE),
    re.compile(r"window\.__INITIAL_STATE__", re.IGNORECASE),
    re.compile(r"window\.__REDUX_STATE__", re.IGNORECASE),
    re.compile(r"data-reactroot", re.IGNORECASE),
    re.compile(r'<div\s+id=["\']ember', re.IGNORECASE),
]

_LOADING_SHELL_PATTERNS = [
    re.compile(r"^loading\.{0,3}$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^please wait\.{0,3}$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"this html file is a template", re.IGNORECASE),
    re.compile(r"you need to enable javascript to run this app", re.IGNORECASE),
]
_MINIMAL_CONTENT_THRESHOLD = 200
_CACHE_MAX_SIZE = 1000
_CACHE_TTL = 3600


class _RenderingCache:
    def __init__(self, max_size: int = _CACHE_MAX_SIZE, ttl: int = _CACHE_TTL):
        self._data: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        self._max_size = max_size
        self._ttl = ttl

    def get(self, domain: str) -> bool | None:
        entry = self._data.get(domain)
        if entry is None:
            return None
        value, ts = entry
        if time.monotonic() - ts > self._ttl:
            self._data.pop(domain, None)
            return None
        self._data.move_to_end(domain)
        return value

    def put(self, domain: str, needs_js: bool) -> None:
        if domain in self._data:
            self._data.move_to_end(domain)
        self._data[domain] = (needs_js, time.monotonic())
        while len(self._data) > self._max_size:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


_cache = _RenderingCache()


_SSR_PROSE_WORDS = 250
_HIDDEN_TAG_RE = re.compile(r"<(/?)(script|style|noscript|template)\b", re.IGNORECASE)
_PARAGRAPH_SPLIT_RE = re.compile(r"<p(?=[\s>])", re.IGNORECASE)
_PARAGRAPH_END_RE = re.compile(r"</p\b", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _without_hidden_blocks(html: str) -> str:
    """The HTML minus script, style, noscript and template elements, in one pass."""
    kept, pos, open_tag = [], 0, None
    for m in _HIDDEN_TAG_RE.finditer(html):
        closing, tag = bool(m.group(1)), m.group(2).lower()
        if open_tag is None and not closing:
            kept.append(html[pos : m.start()])
            open_tag = tag
        elif closing and tag == open_tag:
            pos = m.start()
            open_tag = None
    if open_tag is None:
        kept.append(html[pos:])
    return "".join(kept)


def _has_server_rendered_prose(html: str) -> bool:
    """Whether the HTML already carries an article's worth of paragraph text."""
    words = 0
    for chunk in _PARAGRAPH_SPLIT_RE.split(_without_hidden_blocks(html))[1:]:
        inner = _PARAGRAPH_END_RE.split(chunk, maxsplit=1)[0].partition(">")[2]
        count = len(_TAG_RE.sub(" ", inner).split())
        if count >= 8:
            words += count
        if words >= _SSR_PROSE_WORDS:
            return True
    return False


def _run_heuristics(html: str) -> bool:
    if _has_server_rendered_prose(html):
        return False
    if any(p.search(html) for p in (*_SPA_INDICATORS, *_FRAMEWORK_INDICATORS)):
        return True
    text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", html)).strip()
    if len(text) < _MINIMAL_CONTENT_THRESHOLD and (not html.strip() or "<script" in html.lower()):
        return True
    return any(p.search(text) for p in _LOADING_SHELL_PATTERNS)


def _cache_key(url: str) -> str:
    """Host and path of a page: pages of one site may differ in needing JavaScript."""
    parsed = urlparse(url)
    return f"{parsed.netloc}{parsed.path.rstrip('/') or '/'}"


def needs_js_rendering(html: str, url: str = "") -> bool:
    """Whether HTML looks like it needs JavaScript to show its content.
    @param url str - when given, the answer is cached for that page
    """
    key = _cache_key(url) if url else ""
    if key:
        cached = _cache.get(key)
        if cached is not None:
            return cached
    result = _run_heuristics(html)
    if key and html.strip():
        _cache.put(key, result)
    return result
