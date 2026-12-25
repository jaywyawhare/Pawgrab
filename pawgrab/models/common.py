from enum import StrEnum
from typing import Annotated, Literal

import soupsieve
from pydantic import AfterValidator, BaseModel, Field


def _check_selector(value: str) -> str:
    try:
        soupsieve.compile(value)
    except (soupsieve.SelectorSyntaxError, NotImplementedError) as exc:
        raise ValueError(f"not a valid CSS selector: {str(exc).splitlines()[0]}") from exc
    return value


CssSelector = Annotated[str, AfterValidator(_check_selector)]
TimeRange = Literal["day", "week", "month", "year"]


class OutputFormat(StrEnum):
    MARKDOWN = "markdown"
    HTML = "html"
    TEXT = "text"
    JSON = "json"
    CSV = "csv"
    XML = "xml"

    @property
    def field(self) -> str:
        """Name of the response field that holds this format."""
        return f"{self}_data" if self in (OutputFormat.JSON, OutputFormat.CSV, OutputFormat.XML) else self.value


class JobStatus(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AsyncJobResponse(BaseModel):
    job_id: str
    status: JobStatus
    total_urls: int


class PaginatedJobResult(BaseModel):
    job_id: str
    status: JobStatus
    results: list = []
    error: str | None = None
    page: int | None = Field(default=None, description="Current results page number")
    limit: int | None = Field(default=None, description="Results per page")
    total_results: int | None = Field(default=None, description="Total number of result entries stored")
    has_next: bool | None = Field(default=None, description="Whether more result pages are available")
    error_count: int = Field(default=0, description="Number of entries in the job's error list")
    stop_reason: str | None = Field(default=None, description="Limit that ended the job early: max_pages, max_duration or result_size")


class ErrorResponse(BaseModel):
    success: bool = False
    error: str = Field(description="Human-readable error message")
    code: str | None = Field(default=None, description="Machine-readable error code")
    details: str | None = Field(default=None, description="Additional context about the error")
    request_id: str | None = Field(default=None, description="Request ID for support correlation")


JOB_ID_RESPONSES = {
    400: {"model": ErrorResponse, "description": "Invalid job ID format"},
    404: {"model": ErrorResponse, "description": "Job not found"},
}

QUEUE_RESPONSES = {
    429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    503: {"model": ErrorResponse, "description": "Queue service unavailable"},
}


class WebhookEvent(StrEnum):
    STARTED = "started"
    PAGE = "page"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


WebhookEvents = Annotated[list[WebhookEvent], Field(min_length=1, max_length=5)]


class JobError(BaseModel):
    url: str
    error: str
    code: str = Field(description="Machine-readable error code, e.g. robots_blocked, timeout or fetch_failed")
    status_code: int | None = Field(default=None, description="HTTP status the page answered with, when known")
    at: int = Field(description="Unix time of the failure")


class JobErrorsResponse(BaseModel):
    job_id: str
    status: JobStatus
    errors: list[JobError] = []
    total: int = Field(default=0, description="Number of stored errors")
    page: int
    limit: int
    has_next: bool
