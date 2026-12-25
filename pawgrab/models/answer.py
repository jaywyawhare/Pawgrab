from __future__ import annotations

from typing import Any, Literal

import orjson
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

from pawgrab.engine.fusion import clean_domains, domain_allowed
from pawgrab.models.common import TimeRange

_MAX_SCHEMA_BYTES = 20_000


def _unsupported(node: Any) -> str | None:
    """What a JSON schema uses that is not allowed: references out of it, property names given as patterns, and keywords with a value of the wrong type."""
    if isinstance(node, dict):
        for key in ("properties", "$defs", "definitions"):
            if key in node and not isinstance(node[key], dict):
                return f"a value for {key} that is not an object"
        required = node.get("required", {})
        if not isinstance(required, dict) and not (isinstance(required, list) and all(isinstance(name, str) for name in required)):
            return "a value for required that is not a list of names"
        if "patternProperties" in node:
            return "patternProperties"
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            ref = node.get(key)
            if isinstance(ref, str) and not ref.startswith("#"):
                return ref
        node = list(node.values())
    return next((ref for item in node if (ref := _unsupported(item))), None) if isinstance(node, list) else None


class AnswerRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000, description="What to find out, e.g. 'How long is a drone registration valid in the US, and what does it cost?'")
    json_schema: dict[str, Any] | None = Field(default=None, alias="schema", description="JSON schema for a structured answer in data, on top of the written one")
    urls: list[HttpUrl] = Field(default_factory=list, max_length=10, description="Pages to read first, before any search results")
    include_domains: list[str] | None = Field(default=None, max_length=50, description="Only use these domains and their subdomains as sources")
    exclude_domains: list[str] | None = Field(default=None, max_length=50, description="Never use these domains and their subdomains as sources")
    time_range: TimeRange | None = Field(default=None, description="Only search recent pages")
    region: str = Field(default="us-en", max_length=10, description="Region/locale of the search, e.g. 'us-en'")
    depth: Literal["fast", "standard", "deep"] = Field(
        default="standard", description="fast reads up to 4 pages of one search; standard 8 pages of several searches; deep 16 pages, with a second round for what is missing"
    )
    timeout: int | None = Field(
        default=None, ge=5_000, le=300_000, description="Deadline in ms; at the deadline you get what was found so far. Defaults to 30000, 60000 or 150000 by depth"
    )

    model_config = {"populate_by_name": True}

    @field_validator("json_schema")
    @classmethod
    def _check_schema(cls, value: dict | None) -> dict | None:
        if not value:
            return None
        try:
            size = len(orjson.dumps(value))
        except TypeError as exc:
            raise ValueError("schema is nested too deeply") from exc
        if size > _MAX_SCHEMA_BYTES:
            raise ValueError(f"schema is larger than {_MAX_SCHEMA_BYTES} bytes")
        if part := _unsupported(value):
            raise ValueError(f"schema may only reference itself and use plain properties, not {part[:100]}")
        return value

    @model_validator(mode="after")
    def _check_domains(self):
        if self.include_domains and not clean_domains(self.include_domains):
            raise ValueError("include_domains has no valid domain")
        for url in self.urls:
            if not domain_allowed(str(url), self.include_domains, self.exclude_domains):
                raise ValueError(f"urls and the domain lists disagree about {url.host}")
        return self


class AnswerCitation(BaseModel):
    number: int = Field(description="The [n] used in answer and field_sources")
    url: str
    title: str | None = None
    published_at: str | None = None
    passage: str = Field(description="Supporting text, copied from the fetched page")


class AnswerSource(BaseModel):
    url: str
    title: str | None = None
    published_at: str | None = None
    cited: bool = False
    highlights: list[str] = Field(default_factory=list, description="Best matching passages, given when no written answer was ready in time")


class AnswerResponse(BaseModel):
    success: bool
    question: str
    answer: str | None = Field(default=None, description="Markdown answer with [n] after each supported statement")
    citations: list[AnswerCitation] = Field(default_factory=list)
    data: Any | None = Field(default=None, description="Structured answer when a schema was given")
    field_sources: dict[str, list[int]] = Field(default_factory=dict, description="Citation numbers per field of data, e.g. {'plans[0].price': [2]}")
    unsupported: list[str] = Field(default_factory=list, description="Statements of the answer, and paths of data fields, that no verified passage backs")
    dropped_citations: int = Field(default=0, description="Citations the model gave whose passage is not in the page")
    sources: list[AnswerSource] = Field(default_factory=list, description="Pages that were read")
    queries: list[str] = Field(default_factory=list, description="Searches that were run")
    partial: bool = Field(default=False, description="True when the deadline cut the research or the answer short")
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
