from typing import Any

from pydantic import BaseModel, Field, HttpUrl, PrivateAttr, TypeAdapter, ValidationError, field_validator, model_validator

from pawgrab.config import settings

from .common import AsyncJobResponse, OutputFormat, PaginatedJobResult, WebhookEvents
from .scrape import ScrapeOptions, ScrapeResponse

_url = TypeAdapter(HttpUrl)
_flag = TypeAdapter(bool)


class InvalidUrl(BaseModel):
    url: str
    error: str


def _split_urls(urls: list) -> tuple[list[HttpUrl], list[InvalidUrl]]:
    """Separate the usable URLs from the rest."""
    valid, invalid = [], []
    for raw in urls:
        try:
            valid.append(_url.validate_python(raw))
        except ValidationError as exc:
            invalid.append(InvalidUrl(url=str(raw)[:2000], error=exc.errors()[0]["msg"]))
    return valid, invalid


def _is_set(value: Any) -> bool:
    """Whether a raw request value means true."""
    try:
        return _flag.validate_python(value)
    except ValidationError:
        return False


class BatchOptions(BaseModel):
    scrape_options: ScrapeOptions = Field(default_factory=ScrapeOptions, description="Any /scrape option, applied to every page; its fields override the top-level ones")
    max_concurrency: int | None = Field(default=None, ge=1, le=100, description="Pages of this batch fetched at once, up to the server's limit")


class BatchScrapeRequest(BatchOptions):
    urls: list[HttpUrl] = Field(..., min_length=1, description="URLs to scrape, up to the server's PAWGRAB_BATCH_MAX_URLS (10000 by default)")
    formats: list[OutputFormat] = Field(default=[OutputFormat.MARKDOWN], description="Output formats for scraped content")
    include_metadata: bool = Field(default=True, description="Include page metadata (title, description, language)")
    wait_for_js: bool | None = Field(default=None, description="Force JS rendering (None = auto-detect)")
    webhook_url: HttpUrl | None = Field(default=None, description="URL to POST results to when batch completes")
    webhook_events: WebhookEvents | None = Field(default=None, description="Events to POST to webhook_url: started, page, completed, failed, cancelled. Unset: the final one only")
    ignore_invalid_urls: bool = Field(default=False, description="Skip malformed URLs and report them as invalid_urls instead of refusing the batch")
    _invalid_urls: list[InvalidUrl] = PrivateAttr(default_factory=list)

    @field_validator("urls", mode="before")
    @classmethod
    def _within_server_cap(cls, v: Any) -> Any:
        if isinstance(v, list) and len(v) > settings.batch_max_urls:
            raise ValueError(f"this server accepts at most {settings.batch_max_urls} URLs per batch")
        return v

    @model_validator(mode="after")
    def _check_wait_for_js(self):
        options = self.scrape_options
        if self.wait_for_js is False and "wait_for_js" not in options.model_fields_set and (asked := options.requested()):
            raise ValueError(f"'{next(iter(asked))}' in scrape_options needs the browser and cannot be combined with wait_for_js=false")
        return self

    @model_validator(mode="wrap")
    @classmethod
    def _set_invalid_urls_aside(cls, data: Any, handler):
        invalid: list[InvalidUrl] = []
        if isinstance(data, dict) and _is_set(data.get("ignore_invalid_urls")) and isinstance(data.get("urls"), list):
            if len(data["urls"]) <= settings.batch_max_urls:
                valid, invalid = _split_urls(data["urls"])
                data = {**data, "urls": valid}
        request = handler(data)
        request._invalid_urls = invalid
        return request


class BatchScrapeResponse(AsyncJobResponse):
    invalid_urls: list[InvalidUrl] = Field(default=[], description="URLs left out of the batch because of ignore_invalid_urls")


class BatchJobStatus(PaginatedJobResult):
    urls_scraped: int = Field(default=0, description="URLs processed so far, failed ones included")
    total_urls: int = Field(default=0, description="Total number of URLs in the batch")
    results: list[ScrapeResponse] = []
