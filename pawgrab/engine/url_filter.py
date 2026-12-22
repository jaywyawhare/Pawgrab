from __future__ import annotations

import re
from abc import ABC, abstractmethod
from urllib.parse import parse_qsl, urlencode, urlparse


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
        self.include_re = [re.compile(p) for p in (include_patterns or [])]
        self.exclude_re = [re.compile(p) for p in (exclude_patterns or [])]

    def accept(self, url: str) -> bool:
        path = urlparse(url).path
        if any(p.search(path) for p in self.exclude_re):
            return False
        return not self.include_re or any(p.search(path) for p in self.include_re)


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

    def accept(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        _, dot, ext = path.rpartition(".")
        return dot + ext not in self._BLOCKED_EXTENSIONS


class DuplicateFilter(URLFilter):
    def __init__(self):
        self._seen: set[str] = set()

    def accept(self, url: str) -> bool:
        normalized = self._normalize(url)
        if normalized in self._seen:
            return False
        self._seen.add(normalized)
        return True

    @staticmethod
    def _normalize(url: str) -> str:
        parsed = urlparse(url)
        host = (parsed.hostname or "").removeprefix("www.")
        if parsed.port and parsed.port not in (80, 443):
            host = f"{host}:{parsed.port}"
        path = parsed.path.rstrip("/") or "/"
        if parsed.query:
            query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
            return f"{parsed.scheme}://{host}{path}?{query}"
        return f"{parsed.scheme}://{host}{path}"


class FilterChain(URLFilter):
    def __init__(self, filters: list[URLFilter] | None = None):
        self.filters: list[URLFilter] = filters or []

    def add(self, f: URLFilter) -> FilterChain:
        self.filters.append(f)
        return self

    def accept(self, url: str) -> bool:
        return all(f.accept(url) for f in self.filters)
