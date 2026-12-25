from pydantic import BaseModel, Field, HttpUrl

from .crawl import PathPatterns, SitemapMode


class MapRequest(BaseModel):
    url: HttpUrl
    include_subdomains: bool = Field(default=False, description="Include URLs from subdomains")
    limit: int = Field(default=5000, ge=1, le=10000, description="Maximum number of URLs to return")
    search: str | None = Field(default=None, description="Rank discovered URLs by relevance to this query")
    sitemap: SitemapMode | None = Field(
        default=None,
        description="include: sitemap and page links together; skip: page links only; only: sitemap only. Unset: the sitemap, or page links if there is none",
    )
    include_path_patterns: PathPatterns | None = Field(default=None, description="Only return URLs whose path matches one of these regex patterns")
    exclude_path_patterns: PathPatterns | None = Field(default=None, description="Leave out URLs whose path matches one of these regex patterns")
    ignore_query_parameters: bool = Field(default=False, description="Drop query strings and return each path once")
    include_metadata: bool = Field(default=False, description="Also return `links` with the title, description and lastmod known for each URL")


class MapLink(BaseModel):
    url: str
    title: str | None = None
    description: str | None = None
    lastmod: str | None = Field(default=None, description="Last modification date as written in the sitemap")


class MapResponse(BaseModel):
    success: bool
    url: str
    urls: list[str] = []
    scores: list[float] | None = Field(default=None, description="Relevance scores aligned to `urls`, present only when `search` is given")
    links: list[MapLink] | None = Field(default=None, description="Details aligned to `urls`, present only when `include_metadata` is true")
    total: int = Field(default=0, description="Number of discovered URLs")
    source: str = Field(default="", description="Discovery method used: sitemap, crawl (page links) or sitemap+crawl")
    error: str | None = None
