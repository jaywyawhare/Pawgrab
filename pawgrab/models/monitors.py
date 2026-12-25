from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import orjson
import regex
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from .common import CssSelector, TimeRange

_MAX_SCHEMA_CHARS = 20_000
_FOREIGN_REF_RE = regex.compile(rb'"\$(?:ref|dynamicRef|recursiveRef)":"[^#]')


def _check_pattern(value: str) -> str:
    try:
        regex.compile(value)
    except regex.error as exc:
        raise ValueError(f"'{value}' is not a valid regular expression: {exc}") from exc
    return value


Pattern = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_check_pattern)]


def _check_domain(value: str) -> str:
    domain = value.strip().lower().removeprefix("www.")
    if not regex.fullmatch(r"[^\s/:@]+", domain):
        raise ValueError(f"{value!r} is not a domain such as example.com")
    return domain


Domain = Annotated[str, Field(max_length=253), AfterValidator(_check_domain)]
Selector = Annotated[CssSelector, Field(min_length=1, max_length=2048)]


class MonitorStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PageTarget(_Input):
    type: Literal["page"]
    url: HttpUrl
    include_selectors: list[Selector] = Field(default=[], max_length=50, description="CSS selectors of the regions to watch; the main content when empty")
    exclude_selectors: list[Selector] = Field(default=[], max_length=50, description="CSS selectors removed before comparing")
    only_main_content: bool = Field(default=True, description="Without include_selectors, watch the main content; false watches the whole page")
    ignore_patterns: list[Pattern] = Field(default=[], max_length=20, description="Regular expressions whose matches never count as a change, such as timestamps")
    wait_for_js: bool | None = Field(default=None, description="Render the page in a browser; decided per page when unset")


class SitemapTarget(_Input):
    type: Literal["sitemap"]
    url: HttpUrl = Field(description="A sitemap file (.xml or .xml.gz), or any page of the site whose sitemaps to read")
    include_path_patterns: list[Pattern] = Field(default=[], max_length=50, description="Only watch URLs whose path matches one of these regular expressions")
    exclude_path_patterns: list[Pattern] = Field(default=[], max_length=50, description="Leave out URLs whose path matches one of these regular expressions")


class ExtractTarget(_Input):
    type: Literal["extract"]
    url: HttpUrl
    json_schema: dict[str, Any] = Field(description="JSON Schema of the object to extract and compare field by field")
    prompt: str = Field(default="Extract the fields of the schema from the page.", min_length=1, max_length=2000)
    ignore_patterns: list[Pattern] = Field(default=[], max_length=20, description="Regular expressions removed from the page before it is read")
    wait_for_js: bool | None = None

    @field_validator("json_schema")
    @classmethod
    def _check_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        if value.get("type") != "object" or not isinstance(value.get("properties"), dict) or not value["properties"]:
            raise ValueError("must describe an object with properties")
        try:
            raw = orjson.dumps(value)
        except TypeError as exc:
            raise ValueError("is nested too deeply or has a number that is too large") from exc
        if len(raw) > _MAX_SCHEMA_CHARS:
            raise ValueError(f"is larger than {_MAX_SCHEMA_CHARS} characters")
        if _FOREIGN_REF_RE.search(raw):
            raise ValueError("may only refer to its own parts, with a $ref that starts with #")
        if b'"patternProperties":' in raw:
            raise ValueError("must name its properties; patternProperties is not supported")
        if not isinstance(value.get("required", []), list):
            raise ValueError("must have a list as required")
        return value


class SearchTarget(_Input):
    type: Literal["search"]
    query: str = Field(min_length=1, max_length=500)
    num_results: int = Field(default=10, ge=1, le=20)
    time_range: TimeRange | None = None
    region: str = Field(default="us-en", max_length=10)
    include_domains: list[Domain] = Field(default=[], max_length=50)
    exclude_domains: list[Domain] = Field(default=[], max_length=50)


TargetType = Literal["page", "sitemap", "extract", "search"]
Target = Annotated[PageTarget | SitemapTarget | ExtractTarget | SearchTarget, Field(discriminator="type")]


class MonitorSchedule(_Input):
    interval_minutes: int | None = Field(default=None, ge=1, le=525_600)
    cron: str | None = Field(default=None, min_length=1, max_length=100, description="Cron expression of five fields, used instead of interval_minutes")
    timezone: str = Field(default="UTC", max_length=64, description="Time zone of the cron expression")

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _check_one(self):
        from pawgrab.engine.scheduler import validate_cron

        if (self.interval_minutes is None) == (self.cron is None):
            raise ValueError("give either interval_minutes or cron")
        if self.cron and len(self.cron.split()) > 5:
            raise ValueError("cron must have five fields: minute, hour, day, month and weekday")
        if self.cron:
            validate_cron(self.cron)
        return self


class _MonitorConfig(_Input):
    name: str = Field(min_length=1, max_length=200)
    target: Target
    schedule: MonitorSchedule = Field(default_factory=lambda: MonitorSchedule(interval_minutes=1440))
    goal: str | None = Field(default=None, min_length=1, max_length=2000, description="Plain-language description of the changes that matter, judged by the configured LLM")
    webhook_url: HttpUrl | None = Field(default=None, description="URL to POST changed, failed and recovered events to")


class CreateMonitorRequest(_MonitorConfig):
    pass


class UpdateMonitorRequest(_Input):
    name: str = Field(default="", min_length=1, max_length=200)
    target: Target = Field(default=None, description="Replaces the whole target and starts a new baseline")
    schedule: MonitorSchedule = Field(default=None)
    goal: str | None = Field(default=None, min_length=1, max_length=2000, description="null removes the goal")
    webhook_url: HttpUrl | None = Field(default=None, description="null removes the webhook")
    status: MonitorStatus = Field(default=None, description="paused stops scheduled runs; active resumes them with a run right away")


class MonitorError(BaseModel):
    code: str
    message: str


class MonitorInfo(_MonitorConfig):
    model_config = ConfigDict(extra="ignore")

    monitor_id: str
    status: MonitorStatus
    created_at: int
    updated_at: int
    next_run_at: int | None = Field(default=None, description="Null while paused")
    last_run_at: int | None = None
    last_change_at: int | None = None
    baseline_at: int | None = Field(default=None, description="When the stored snapshot was taken; null before the first successful run")
    consecutive_failures: int = Field(default=0, description="Failed runs since the last successful one")
    last_error: MonitorError | None = Field(default=None, description="Why the latest run failed; null when it succeeded")
    undelivered_events: int = Field(default=0, description="Webhook events given up on since the last accepted one")
    active_run_id: str | None = Field(default=None, description="Run that is queued or in progress")


class MonitorDetail(MonitorInfo):
    snapshot: dict[str, Any] | None = Field(default=None, description="What runs compare against, when requested")


class MonitorListResponse(BaseModel):
    monitors: list[MonitorInfo]
    total: int
    page: int
    limit: int
    has_next: bool


class Judgment(BaseModel):
    matters: bool
    reason: str = ""


class MonitorRun(BaseModel):
    run_id: str
    monitor_id: str
    trigger: Literal["schedule", "manual"]
    status: RunStatus
    created_at: int
    started_at: int | None = None
    finished_at: int | None = None
    baseline: bool = Field(default=False, description="The run stored the first snapshot instead of comparing")
    change_id: str | None = Field(default=None, description="Change found by the run")
    judgment: Judgment | None = Field(default=None, description="Verdict on a difference, when the monitor has a goal")
    error: MonitorError | None = None


class MonitorRunList(BaseModel):
    runs: list[MonitorRun]
    total: int
    page: int
    limit: int
    has_next: bool


class FieldChange(BaseModel):
    path: str
    change: Literal["added", "removed", "modified"]
    old: Any = None
    new: Any = None


class SearchHit(BaseModel):
    url: str
    title: str = ""
    snippet: str = ""


class MonitorChange(BaseModel):
    change_id: str
    monitor_id: str
    run_id: str
    detected_at: int
    target_type: TargetType
    summary: str
    added_count: int = Field(default=0, description="Lines, URLs, fields or results added")
    removed_count: int = 0
    modified_count: int = Field(default=0, description="Fields with a new value")
    diff: str | None = Field(default=None, description="Unified line diff of a page")
    fields: list[FieldChange] = Field(default=[], description="Field-level changes of extracted data")
    added_urls: list[str] = []
    removed_urls: list[str] = []
    new_results: list[SearchHit] = []
    truncated: bool = Field(default=False, description="The details were cut to a size limit; the counts are exact")
    judgment: Judgment | None = None


class MonitorChangeList(BaseModel):
    changes: list[MonitorChange]
    total: int
    page: int
    limit: int
    has_next: bool
