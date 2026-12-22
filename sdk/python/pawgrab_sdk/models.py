from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ScrapeOptions:
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    wait_for_js: bool | None = None
    timeout: int = 30000
    include_metadata: bool = True
    headers: dict[str, str] | None = None
    cookies: dict[str, str] | None = None
    screenshot: bool = False
    pdf: bool = False
    actions: list[dict] | None = None
    cache_ttl: int | None = None
    session_id: str | None = None
    llm_ready: bool = False
    css_selector: str | None = None
    excluded_tags: list[str] | None = None

    def to_dict(self) -> dict:
        optional = {k: v for k, v in vars(self).items() if k != "formats" and v != getattr(ScrapeOptions, k) and v not in (None, "", [], {})}
        return {"formats": self.formats, **optional}


@dataclass
class AgentOptions:
    urls: list[str] = field(default_factory=list)
    schema: dict | None = None
    effort: str | None = None
    max_steps: int | None = None
    allowed_domains: list[str] = field(default_factory=list)
    timeout: int | None = None

    def to_dict(self) -> dict:
        return {key: value for key, value in vars(self).items() if value}


@dataclass
class CrawlOptions:
    max_pages: int = 10
    max_depth: int = 3
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    strategy: str = "bfs"
    webhook_url: str | None = None
    allowed_domains: list[str] | None = None
    blocked_domains: list[str] | None = None
    include_path_patterns: list[str] | None = None
    exclude_path_patterns: list[str] | None = None
    keywords: list[str] | None = None

    def to_dict(self) -> dict:
        always = ("max_pages", "max_depth", "formats", "strategy")
        return {key: value for key, value in vars(self).items() if value or key in always}


@dataclass
class SearchOptions:
    num_results: int = 5
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    include_metadata: bool = True

    def to_dict(self) -> dict:
        return dict(vars(self))


@dataclass
class ScrapeResponse:
    success: bool
    url: str
    markdown: str | None = None
    html: str | None = None
    text: str | None = None
    metadata: dict | None = None
    cache_hit: bool = False
    warnings: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> ScrapeResponse:
        return cls(
            success=data.get("success", False),
            url=data.get("url", ""),
            markdown=data.get("markdown"),
            html=data.get("html"),
            text=data.get("text"),
            metadata=data.get("metadata"),
            cache_hit=data.get("cache_hit", False),
            warnings=data.get("warnings", []),
            raw=data,
        )


@dataclass
class AgentResponse:
    success: bool
    data: Any = None
    sources: list[str] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    error: str | None = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> AgentResponse:
        return cls(
            success=data.get("success", False),
            data=data.get("data"),
            sources=data.get("sources", []),
            steps=data.get("steps", []),
            error=data.get("error"),
            raw=data,
        )


@dataclass
class CrawlJob:
    job_id: str
    status: str
    url: str
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> CrawlJob:
        return cls(
            job_id=data.get("job_id", ""),
            status=data.get("status", ""),
            url=data.get("url", ""),
            raw=data,
        )


@dataclass
class CrawlStatus:
    job_id: str
    status: str
    pages_scraped: int = 0
    results: list[dict] = field(default_factory=list)
    error: str | None = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> CrawlStatus:
        return cls(
            job_id=data.get("job_id", ""),
            status=data.get("status", ""),
            pages_scraped=data.get("pages_scraped", 0),
            results=data.get("results", []),
            error=data.get("error"),
            raw=data,
        )
