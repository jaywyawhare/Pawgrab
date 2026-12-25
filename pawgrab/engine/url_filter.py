from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from urllib.parse import urlparse

import regex

from pawgrab.engine.crawl_scope import dedupe_key
from pawgrab.engine.documents.detect import DOCUMENT_EXTENSIONS

_MATCH_TIMEOUT_S = 0.1
_MAX_MATCHED_CHARS = 2_000


class SlowPatternError(ValueError):
    pass


class URLFilter(ABC):
    @abstractmethod
    def accept(self, url: str) -> bool:
        """Whether the crawl should visit a URL."""


class DomainFilter(URLFilter):
    def __init__(
        self,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
    ):
        self.allowed_domains = {self._normalize(d) for d in allowed_domains} if allowed_domains else None
        self.blocked_domains = {self._normalize(d) for d in blocked_domains or []}

    @staticmethod
    def _normalize(netloc: str) -> str:
        """``Host[:port]`` in lower case, without ``www.``, user info or a default port."""
        host = netloc.strip().lower().rpartition("@")[2].removeprefix("www.")
        return host.removesuffix(":80").removesuffix(":443")

    def accept(self, url: str) -> bool:
        domain = self._normalize(urlparse(url).netloc)
        if domain in self.blocked_domains:
            return False
        return self.allowed_domains is None or domain in self.allowed_domains


class PathFilter(URLFilter):
    def __init__(
        self,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ):
        self.include_re = [regex.compile(p) for p in (include_patterns or [])]
        self.exclude_re = [regex.compile(p) for p in (exclude_patterns or [])]

    @staticmethod
    def _matches(patterns: list[regex.Pattern], path: str) -> bool:
        """Whether any pattern matches, raising SlowPatternError for one that backtracks without end."""
        for pattern in patterns:
            try:
                if pattern.search(path, timeout=_MATCH_TIMEOUT_S, concurrent=True):
                    return True
            except TimeoutError:
                raise SlowPatternError(f"Path pattern takes too long to match: {pattern.pattern}") from None
        return False

    def accept(self, url: str) -> bool:
        path = urlparse(url).path[:_MAX_MATCHED_CHARS]
        if self._matches(self.exclude_re, path):
            return False
        return not self.include_re or self._matches(self.include_re, path)


class ContentTypeFilter(URLFilter):
    _BLOCKED_EXTENSIONS = frozenset(
        {
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".svg",
            ".webp",
            ".ico",
            ".bmp",
            ".mp3",
            ".mp4",
            ".avi",
            ".mov",
            ".wmv",
            ".flv",
            ".webm",
            ".zip",
            ".tar",
            ".gz",
            ".rar",
            ".7z",
            ".pdf",
            ".doc",
            ".docx",
            ".xls",
            ".xlsx",
            ".ppt",
            ".pptx",
            ".exe",
            ".dmg",
            ".apk",
            ".msi",
            ".css",
            ".js",
            ".woff",
            ".woff2",
            ".ttf",
            ".eot",
        }
    )

    def __init__(self, documents: bool = False):
        self._blocked = self._BLOCKED_EXTENSIONS - DOCUMENT_EXTENSIONS if documents else self._BLOCKED_EXTENSIONS

    def accept(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        _, dot, ext = path.rpartition(".")
        return dot + ext not in self._blocked


class DuplicateFilter(URLFilter):
    def __init__(self, key: Callable[[str], str] = dedupe_key):
        self._seen: set[str] = set()
        self._key = key

    def accept(self, url: str) -> bool:
        normalized = self._key(url)
        if normalized in self._seen:
            return False
        self._seen.add(normalized)
        return True


class FilterChain(URLFilter):
    def __init__(self, filters: list[URLFilter] | None = None):
        self.filters: list[URLFilter] = filters or []

    def add(self, f: URLFilter) -> FilterChain:
        self.filters.append(f)
        return self

    def accept(self, url: str) -> bool:
        return all(f.accept(url) for f in self.filters)
