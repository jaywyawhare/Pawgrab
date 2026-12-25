from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import date
from typing import Any, Literal, TypeVar

from pawgrab_sdk.types import (
    CrawlSettings,
    DocumentInfo,
    DocumentOptions,
    NetworkResponse,
    PageAction,
    PageDetails,
    PageImage,
    PageLink,
    ParseRule,
    PdfOptions,
    PhoneNumber,
    RawBody,
    ScreenshotOptions,
    SitemapMode,
    Viewport,
    WebhookEvent,
)

ResponseType = TypeVar("ResponseType", bound="Response")


@dataclass(kw_only=True)
class PageOutputOptions:
    links: bool = False
    images: bool = False
    emails: bool = False
    phone_numbers: bool = False
    page_metadata: bool = False
    include_links: bool = True
    include_images: bool = True
    parse_rules: dict[str, str | ParseRule] | None = None

    def to_dict(self) -> dict:
        """The formats and every option that differs from its default."""
        return {k: v for k, v in vars(self).items() if k == "formats" or (v != getattr(type(self), k) and v not in (None, "", [], {}))}


@dataclass
class ScrapeOptions(PageOutputOptions):
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    wait_for_js: bool | None = None
    timeout: int = 30000
    include_metadata: bool = True
    headers: dict[str, str] | None = None
    cookies: dict[str, str] | None = None
    screenshot: bool = False
    pdf: bool = False
    actions: list[PageAction] | None = None
    cache_ttl: int | None = None
    session_id: str | None = None
    llm_ready: bool = False
    css_selector: str | None = None
    excluded_tags: list[str] | None = None
    excluded_selector: str | None = None
    raw_html: bool = False
    raw_base64: bool = False
    image_dimensions: bool = False
    viewport: Viewport | None = None
    mobile: bool = False
    color_scheme: Literal["light", "dark"] | None = None
    wait_until: Literal["domcontentloaded", "load", "networkidle"] | None = None
    wait_for_selector: str | None = None
    block_popups: bool = False
    block_ads: bool = False
    screenshot_fullpage: bool = True
    screenshot_options: ScreenshotOptions | None = None
    pdf_options: PdfOptions | None = None
    network_urls: list[str] | None = None
    document: DocumentOptions | None = None
    profile: str | None = None
    only_main_content: bool = True
    word_count_threshold: int | None = None
    content_filter: Literal["pruning", "bm25"] | None = None
    content_filter_query: str | None = None
    citations: bool = False
    fit_markdown_query: str | None = None
    fit_markdown_top_k: int = 5
    follow_next: int = 0
    monitor: bool = False
    monitor_ttl: int | None = None
    browser_type: Literal["chromium", "firefox", "webkit"] | None = None
    geolocation: dict[str, float] | None = None
    text_mode: bool = False
    scroll_to_bottom: bool = False
    capture_network: bool = False
    capture_console: bool = False
    capture_mhtml: bool = False
    capture_ssl: bool = False
    capture_websocket: bool = False
    extract_media: bool = False
    summary: bool = False
    question: str | None = None
    highlights: bool = False

    def for_job(self) -> dict:
        """The options as scrape_options of a job, leaving out default formats so that the job's own apply."""
        options = self.to_dict()
        if self.formats == ["markdown"]:
            del options["formats"]
        return options


@dataclass
class ParseOptions(PageOutputOptions):
    url: str | None = None
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    css_selector: str | None = None
    excluded_tags: list[str] | None = None
    excluded_selector: str | None = None
    word_count_threshold: int | None = None
    content_filter: Literal["pruning", "bm25"] | None = None
    content_filter_query: str | None = None


@dataclass
class AgentOptions:
    urls: list[str] = field(default_factory=list)
    schema: dict | None = None
    effort: str | None = None
    max_steps: int | None = None
    allowed_domains: list[str] = field(default_factory=list)
    timeout: int | None = None
    only_urls: bool = False
    max_tokens: int | None = None
    max_seconds: int | None = None

    def to_dict(self) -> dict:
        return {key: value for key, value in vars(self).items() if value}


@dataclass
class CrawlOptions:
    max_pages: int | None = None
    max_depth: int | None = None
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    strategy: Literal["bfs", "dfs", "best_first"] | None = None
    webhook_url: str | None = None
    allowed_domains: list[str] | None = None
    blocked_domains: list[str] | None = None
    include_path_patterns: list[str] | None = None
    exclude_path_patterns: list[str] | None = None
    keywords: list[str] | None = None
    prompt: str | None = None
    scrape_options: ScrapeOptions | None = None
    sitemap: SitemapMode | None = None
    ignore_query_parameters: bool | None = None
    dedupe_similar_urls: bool | None = None
    delay: float | None = None
    max_concurrency: int | None = None
    max_duration: int | None = None
    webhook_events: list[WebhookEvent] | None = None
    profile: str | None = None
    include_metadata: bool | None = None
    resume_job_id: str | None = None

    def to_dict(self) -> dict:
        """The options that were given; the server's defaults, or the settings generated from prompt, apply to the rest."""
        given = {key: value for key, value in vars(self).items() if value is not None}
        return {**given, "scrape_options": self.scrape_options.for_job()} if self.scrape_options else given


@dataclass
class SearchOptions:
    num_results: int = 5
    formats: list[str] = field(default_factory=lambda: ["markdown"])
    include_metadata: bool = True
    page: int = 1
    time_range: Literal["day", "week", "month", "year"] | None = None
    safesearch: Literal[0, 1, 2] = 0
    region: str = "us-en"
    category: Literal["general", "news", "images", "videos"] = "general"
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None
    scrape: bool = True
    prefer_index: bool = False
    queries: list[str] = field(default_factory=list)
    vertical: Literal["web", "news", "papers", "developer", "government"] = "web"
    developer_types: list[Literal["repos", "issues", "questions", "packages", "docs"]] = field(default_factory=list)
    from_date: date | str | None = None
    to_date: date | str | None = None
    sort: Literal["relevance", "date"] = "relevance"
    highlights: bool = False
    highlight_chars: int = 1000

    def to_dict(self) -> dict:
        return {key: str(value) if isinstance(value, date) else value for key, value in vars(self).items() if value is not None}


@dataclass
class AnswerOptions:
    schema: dict | None = None
    urls: list[str] = field(default_factory=list)
    include_domains: list[str] | None = None
    exclude_domains: list[str] | None = None
    time_range: Literal["day", "week", "month", "year"] | None = None
    region: str | None = None
    depth: Literal["fast", "standard", "deep"] | None = None
    timeout: int | None = None

    def to_dict(self) -> dict:
        return {key: value for key, value in vars(self).items() if value}


@dataclass(kw_only=True)
class Response:
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls: type[ResponseType], data: dict) -> ResponseType:
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data}, raw=data)


@dataclass(kw_only=True)
class PageOutputs(Response):
    links: list[PageLink] | None = None
    images: list[PageImage] | None = None
    emails: list[str] | None = None
    phone_numbers: list[PhoneNumber] | None = None
    page_metadata: PageDetails | None = None
    parsed: dict[str, Any] | None = None


@dataclass
class ScrapeResponse(PageOutputs):
    success: bool = False
    url: str = ""
    markdown: str | None = None
    html: str | None = None
    text: str | None = None
    metadata: dict | None = None
    cache_hit: bool = False
    warnings: list[str] = field(default_factory=list)
    raw_html: str | None = None
    raw_base64: RawBody | None = None
    error: str | None = None
    json_data: list[dict] | None = None
    csv_data: str | None = None
    xml_data: str | None = None
    screenshot_base64: str | None = None
    pdf_base64: str | None = None
    diff: Any = None
    screenshot_diff: dict | None = None
    network_requests: list[dict] | None = None
    network_responses: list[NetworkResponse] | None = None
    console_logs: list[dict] | None = None
    mhtml_base64: str | None = None
    media: dict | None = None
    ssl_certificate: dict | None = None
    websocket_messages: list[dict] | None = None
    summary: str | None = None
    answer: str | None = None
    highlights: list[str] | None = None
    document: DocumentInfo | None = None


@dataclass
class ParseResponse(PageOutputs):
    success: bool = False
    markdown: str | None = None
    html: str | None = None
    text: str | None = None
    json_data: list[dict] | None = None
    csv_data: str | None = None
    xml_data: str | None = None
    title: str | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class FileParseResponse(ParseResponse):
    document: DocumentInfo | None = None


@dataclass
class Logo:
    data: bytes
    content_type: str
    type: str
    source: str
    background: str


@dataclass
class AgentResponse(Response):
    success: bool = False
    data: Any = None
    sources: list[str] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    error: str | None = None
    field_sources: dict[str, list[str]] = field(default_factory=dict)
    partial: dict | None = None
    total_tokens: int = 0
    llm_tokens: int = 0
    stop_reason: str | None = None


@dataclass
class CrawlJob(Response):
    job_id: str = ""
    status: str = ""
    url: str = ""
    settings: CrawlSettings | None = None


@dataclass
class CrawlStatus(Response):
    job_id: str = ""
    status: str = ""
    pages_scraped: int = 0
    results: list[dict] = field(default_factory=list)
    error: str | None = None
    error_count: int = 0
    stop_reason: str | None = None
