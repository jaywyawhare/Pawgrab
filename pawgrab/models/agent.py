from __future__ import annotations

from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import orjson
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

from pawgrab.config import settings
from pawgrab.models.common import JobStatus, PaginatedJobResult

_MAX_SCHEMA_BYTES = 100_000


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class StopReason(StrEnum):
    COMPLETED = "completed"
    STEP_LIMIT = "step_limit"
    TOKEN_LIMIT = "token_limit"
    TIME_LIMIT = "time_limit"
    INVALID_ANSWER = "invalid_answer"
    LLM_ERROR = "llm_error"


class AgentRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000, description="Natural-language goal, e.g. 'find the pricing tiers and their monthly cost'")
    urls: list[HttpUrl] = Field(default_factory=list, max_length=100, description="Optional seed URLs; if empty the agent derives them via web search")
    json_schema: dict[str, Any] | None = Field(default=None, alias="schema", description="JSON schema the final data must satisfy")
    effort: Effort = Field(default_factory=lambda: Effort(settings.agent_default_effort), description="Step budget; defaults to PAWGRAB_AGENT_DEFAULT_EFFORT")
    max_steps: int | None = Field(default=None, ge=1, le=200, description="Overrides the effort-derived step budget")
    allowed_domains: list[str] = Field(default_factory=list, max_length=200, description="If set, the agent may only navigate to these domains")
    timeout: int = Field(default=30_000, ge=1_000, le=120_000, description="Per-fetch timeout in ms")
    only_urls: bool = Field(default=False, description="Read the given urls and nothing else: no search, no followed links")
    max_tokens: int | None = Field(
        default=None, ge=2_000, le=5_000_000, description="Stop researching near this many estimated LLM tokens, input and output, and answer from what was read"
    )
    max_seconds: int | None = Field(default=None, ge=5, le=7_200, description="Time limit for the run; the server's own limits still apply")

    model_config = {"populate_by_name": True}

    @field_validator("allowed_domains")
    @classmethod
    def _host_of_urls(cls, v: list[str]) -> list[str]:
        """Accept a URL where a domain is meant."""
        return [(urlsplit(d).hostname or d) if "://" in d else d for d in v]

    @field_validator("json_schema")
    @classmethod
    def _check_schema(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return v
        try:
            size = len(orjson.dumps(v))
        except TypeError as exc:
            raise ValueError(f"schema cannot be used: {exc}") from None
        if size > _MAX_SCHEMA_BYTES:
            raise ValueError(f"schema is larger than {_MAX_SCHEMA_BYTES} bytes")
        types = v.get("type", "object")
        if types != "object" and not (isinstance(types, list) and "object" in types):
            raise ValueError("schema must describe an object: the result is always one")
        if not isinstance(v.get("properties", {}), dict):
            raise ValueError("schema 'properties' must be an object")
        return v

    @model_validator(mode="after")
    def _check_urls(self):
        if self.only_urls and not self.urls:
            raise ValueError("only_urls requires 'urls'")
        return self

    @model_validator(mode="after")
    def _check_token_budget(self):
        fixed = (len(self.prompt) + len(orjson.dumps(self.json_schema or {}))) // 4
        if self.max_tokens and 2 * fixed > self.max_tokens:
            raise ValueError(f"max_tokens is too small: the prompt and schema alone take about {fixed} tokens of each LLM call")
        return self

    def run_arguments(self) -> dict[str, Any]:
        """Arguments of run_agent for this request."""
        return {**self.model_dump(include=set(AgentRequest.model_fields)), "urls": [str(u) for u in self.urls]}


class AgentJobRequest(AgentRequest):
    webhook_url: HttpUrl | None = Field(default=None, description="URL to POST the job's outcome to")


class AgentStep(BaseModel):
    action: str = Field(description="fetch | search | finish | repair")
    url: str | None = None
    query: str | None = None
    reason: str = ""
    tokens: int = 0
    ok: bool = Field(default=True, description="Whether the step did what it set out to do")
    elapsed_ms: int = Field(default=0, description="Milliseconds from the start of the run to the end of the step")


class AgentResponse(BaseModel):
    success: bool
    data: dict[str, Any] | None = None
    sources: list[str] = Field(default_factory=list)
    steps: list[AgentStep] = Field(default_factory=list)
    total_tokens: int = 0
    error: str | None = None
    field_sources: dict[str, list[str]] = Field(default_factory=dict, description="For each top-level field of data, the pages it was read from")
    partial: dict[str, Any] | None = Field(default=None, description="Best answer of a failed run; it does not satisfy the schema")
    llm_tokens: int = Field(default=0, description="Estimated LLM tokens used, input and output")
    stop_reason: StopReason | None = Field(default=None, description="Why the research ended")


class AgentJob(BaseModel):
    job_id: str
    status: JobStatus
    prompt: str = Field(default="", description="Start of the job's prompt")
    created_at: int = 0
    finished_at: int | None = None
    error: str | None = None


class AgentJobStatus(AgentJob):
    steps_taken: int = 0
    result: AgentResponse | None = Field(default=None, description="The run's result, once it has ended")


class AgentJobList(BaseModel):
    jobs: list[AgentJob]
    total: int
    page: int
    limit: int
    has_next: bool


class AgentTrace(PaginatedJobResult):
    results: list[AgentStep] = Field(default_factory=list, description="Steps in the order they ended")
