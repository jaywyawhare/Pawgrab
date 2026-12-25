from typing import Any

from pydantic import BaseModel, Field, HttpUrl


class SiteRequest(BaseModel):
    url: HttpUrl
    parser: str | None = Field(default=None, max_length=50, description="Parser name from GET /extract/sites, to choose when several handle the URL. Default: the best match")
    limit: int = Field(default=50, ge=1, le=500, description="Most items to return where the page has a list: reviews, comments, answers, posts, tags or feed items")


class SiteResponse(BaseModel):
    success: bool
    url: str
    parser: str = Field(description="The parser that read the page")
    data: dict[str, Any] = Field(description="Structured fields; their names depend on the parser")


class SiteInfo(BaseModel):
    name: str
    description: str
    example: str = Field(description="A URL this parser handles")


class SiteList(BaseModel):
    success: bool
    count: int
    parsers: list[SiteInfo]
