import re
from enum import StrEnum
from re._parser import SubPattern, parse
from typing import Annotated

import regex
from pydantic import AfterValidator, BaseModel, Field, HttpUrl, field_validator

from pawgrab.config import settings

from .common import JobStatus, OutputFormat, PaginatedJobResult, WebhookEvents
from .profile import ProfileName
from .scrape import ScrapeOptions, ScrapeResponse

CrawlStatus = JobStatus
_MAX_PATTERN_SIZE = 5_000


class CrawlStrategyType(StrEnum):
    BFS = "bfs"
    DFS = "dfs"
    BEST_FIRST = "best_first"


class SitemapMode(StrEnum):
    INCLUDE = "include"
    SKIP = "skip"
    ONLY = "only"


def _unrolled_size(node) -> int:
    """Size of a parsed pattern once its minimum repetitions are written out, as the matcher does in memory."""
    if isinstance(node, SubPattern):
        return sum(max(1, arg[0]) * _unrolled_size(arg[2]) if str(op).endswith("REPEAT") else _unrolled_size(arg) for op, arg in node)
    return sum(map(_unrolled_size, node)) if isinstance(node, (tuple, list)) else 1


def _check_patterns(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        if len(pattern) > 500:
            raise ValueError("path pattern exceeds 500 characters")
        try:
            size = _unrolled_size(parse(pattern))
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(f"'{pattern}' is not a valid regular expression: {exc}") from exc
        if size > _MAX_PATTERN_SIZE:
            raise ValueError(f"'{pattern}' repeats too much")
        try:
            regex.compile(pattern)
        except regex.error as exc:
            raise ValueError(f"'{pattern}' is not a valid regular expression: {exc}") from exc
    return patterns


PathPatterns = Annotated[list[str], Field(max_length=50), AfterValidator(_check_patterns)]


class CrawlParamsBase(BaseModel):
    url: HttpUrl
    max_pages: int = Field(default=10, ge=1, description="Maximum number of pages to crawl, up to the server's PAWGRAB_CRAWL_MAX_PAGES (10000 by default)")
    max_depth: int = Field(default=3, ge=1, le=10, description="Maximum link depth from the start URL")
    formats: list[OutputFormat] = Field(default=[OutputFormat.MARKDOWN], description="Output formats for scraped content")
    webhook_url: HttpUrl | None = Field(default=None, description="URL to POST results to when job completes")
    strategy: CrawlStrategyType = Field(default=CrawlStrategyType.BFS, description="Crawl strategy: bfs, dfs, or best_first")

    @field_validator("max_pages")
    @classmethod
    def _within_server_cap(cls, v: int) -> int:
        if v > settings.crawl_max_pages:
            raise ValueError(f"this server crawls at most {settings.crawl_max_pages} pages per job")
        return v


class CrawlOptions(BaseModel):
    scrape_options: ScrapeOptions = Field(
        default_factory=ScrapeOptions,
        description="Any /scrape option, applied to every page; its `formats` override the top-level ones. Crawls always fetch fresh pages, so cache_ttl has no effect. "
        "With `document`, links to PDFs and Office files are followed too",
    )
    sitemap: SitemapMode | None = Field(
        default=None,
        description="include: also crawl the sitemap's pages; skip: never read it; only: crawl just its pages, following no links. Unset: read it when the start page has no links",
    )
    ignore_query_parameters: bool = Field(default=False, description="Treat URLs that differ only in their query string as one page")
    dedupe_similar_urls: bool = Field(default=False, description="Also treat index files, repeated slashes, letter case and session IDs in URLs as the same page")
    delay: float | None = Field(default=None, ge=0, le=60, description="Seconds between page starts. One page at a time unless max_concurrency is set")
    max_concurrency: int | None = Field(default=None, ge=1, le=100, description="Pages of this crawl fetched at once, up to the server's limit")
    max_duration: int | None = Field(default=None, ge=10, description="Seconds after which the crawl ends with the pages it has, up to the server's limit")


class CrawlRequest(CrawlParamsBase, CrawlOptions):
    prompt: str | None = Field(
        default=None, min_length=1, max_length=2000, description="Plain-language description of what to crawl; an LLM turns it into settings, which explicit fields override"
    )
    webhook_events: WebhookEvents | None = Field(default=None, description="Events to POST to webhook_url: started, page, completed, failed, cancelled. Unset: the final one only")
    include_metadata: bool = Field(default=True, description="Include page metadata (title, description, language)")
    resume_job_id: str | None = Field(default=None, description="Job ID of a previous crawl to resume")
    allowed_domains: list[str] | None = Field(default=None, max_length=200, description="Only follow links to these domains")
    blocked_domains: list[str] | None = Field(default=None, max_length=200, description="Never follow links to these domains")
    include_path_patterns: PathPatterns | None = Field(default=None, description="Only follow URLs matching these regex patterns")
    exclude_path_patterns: PathPatterns | None = Field(default=None, description="Skip URLs matching these regex patterns")
    keywords: list[str] | None = Field(default=None, max_length=200, description="Keywords for best_first strategy scoring")
    profile: ProfileName | None = Field(default=None, description="Saved browser profile whose cookies and local storage to use on every page")


class CrawlPreviewRequest(BaseModel):
    url: HttpUrl
    prompt: str = Field(min_length=1, max_length=2000, description="Plain-language description of what to crawl")


class CrawlSettings(BaseModel):
    include_path_patterns: PathPatterns | None = None
    exclude_path_patterns: PathPatterns | None = None
    max_pages: int | None = Field(default=None, ge=1)
    max_depth: int | None = Field(default=None, ge=1, le=10)
    sitemap: SitemapMode | None = None
    ignore_query_parameters: bool | None = None
    strategy: CrawlStrategyType | None = None
    keywords: list[str] | None = Field(default=None, max_length=20)
    delay: float | None = Field(default=None, ge=0, le=60)


class CrawlPreviewResponse(BaseModel):
    success: bool = True
    url: str
    settings: CrawlSettings


class CrawlResponse(BaseModel):
    job_id: str
    status: JobStatus
    url: str
    settings: CrawlSettings | None = Field(default=None, description="Settings generated from `prompt`; explicit request fields took precedence")


class CrawlJobStatus(PaginatedJobResult):
    pages_scraped: int = Field(default=0, description="Number of pages successfully scraped so far")
    total_pages: int | None = Field(default=None, description="Estimated total pages (known after sitemap discovery)")
    results: list[ScrapeResponse] = []


class ActiveCrawl(BaseModel):
    job_id: str
    url: str
    status: JobStatus
    pages_scraped: int = 0
    max_pages: int
    max_depth: int
    created_at: int


class ActiveCrawlsResponse(BaseModel):
    crawls: list[ActiveCrawl] = []
    total: int = Field(default=0, description="Crawls that are queued or running, including any beyond `limit`")
