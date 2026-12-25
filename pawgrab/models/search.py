from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from pawgrab.engine.fusion import clean_domains

from .common import OutputFormat, TimeRange
from .scrape import ScrapeResponse


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500, description="Search query")
    num_results: int = Field(default=5, ge=1, le=10, description="Number of search results to scrape")
    formats: list[OutputFormat] = Field(default=[OutputFormat.MARKDOWN], description="Output formats for scraped content")
    include_metadata: bool = Field(default=True, description="Include page metadata")

    page: int = Field(default=1, ge=1, le=20, description="Result page number")
    time_range: TimeRange | None = Field(default=None, description="Restrict results to a recent time window")
    safesearch: Literal[0, 1, 2] = Field(default=0, description="0=off, 1=moderate, 2=strict")
    region: str = Field(default="us-en", max_length=10, description="Region/locale, e.g. 'us-en', 'uk-en'")
    category: Literal["general", "news", "images", "videos"] = Field(default="general", description="Result category")
    include_domains: list[str] | None = Field(default=None, max_length=50, description="Only keep results from these domains (e.g. ['example.com'] includes subdomains)")
    exclude_domains: list[str] | None = Field(default=None, max_length=50, description="Drop results from these domains (e.g. ['pinterest.com'])")
    scrape: bool = Field(default=True, description="Scrape each result; if false, return SERP metadata only")
    prefer_index: bool = Field(default=False, description="Answer scraped content from the local content index when a result URL is already cached, avoiding a live fetch")
    queries: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=4, description="More queries to run at the same time; results of all queries are merged by reciprocal rank fusion without duplicates"
    )
    vertical: Literal["web", "news", "papers", "developer", "government"] = Field(
        default="web",
        description="What to search: the web, dated news articles, research papers, developer sources (repositories, issues, Q&A, packages, docs) or official government sites",
    )
    developer_types: list[Literal["repos", "issues", "questions", "packages", "docs"]] = Field(
        default_factory=list, max_length=5, description="With vertical=developer, the kinds to search; empty means all"
    )
    from_date: date | None = Field(default=None, description="Earliest publication date (YYYY-MM-DD); not for vertical=web or developer")
    to_date: date | None = Field(default=None, description="Latest publication date (YYYY-MM-DD); not for vertical=web or developer")
    sort: Literal["relevance", "date"] = Field(default="relevance", description="Order of results; date puts the newest first and is not for vertical=web")
    highlights: bool = Field(default=False, description="Read each result page and add its best matching passages to search_results, without an LLM; works with scrape=false too")
    highlight_chars: int = Field(default=1000, ge=100, le=5000, description="Combined length of the highlights of one result")

    @model_validator(mode="after")
    def _check_vertical(self):
        if self.vertical in ("web", "developer") and (self.from_date or self.to_date):
            raise ValueError("from_date and to_date need vertical news, papers or government")
        if self.vertical == "web" and self.sort == "date":
            raise ValueError("sort=date needs a vertical other than web")
        if self.vertical != "web" and self.category != "general":
            raise ValueError("category only applies to vertical=web")
        if self.vertical != "developer" and self.developer_types:
            raise ValueError("developer_types only applies to vertical=developer")
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("from_date is after to_date")
        if self.include_domains and not clean_domains(self.include_domains):
            raise ValueError("include_domains has no valid domain")
        return self


class SearchResponse(BaseModel):
    success: bool
    query: str
    results: list[ScrapeResponse] = []
    total: int = Field(default=0, description="Number of successfully scraped results")
    failed_urls: list[str] = Field(default_factory=list, description="URLs that failed to scrape")

    search_results: list[dict] = Field(default_factory=list, description="Ranked SERP items (position/title/link/snippet/type/engines/score)")
    answers: list[str] = Field(default_factory=list, description="Instant answers (calculator, definitions, etc.)")
    infoboxes: list[dict] = Field(default_factory=list, description="Knowledge/abstract infoboxes")
    suggestions: list[str] = Field(default_factory=list, description="Related-search suggestions")
    corrections: list[str] = Field(default_factory=list, description="Spelling corrections / did-you-mean")
    unresponsive_engines: list[str] = Field(default_factory=list, description="Engines that returned nothing")
    served_by: list[str] = Field(default_factory=list, description="Engines whose results were used")
    timings: list[dict] = Field(default_factory=list, description="Per-engine latency (ms)")
    page: int = Field(default=1, description="Result page number")
    error: str | None = None
