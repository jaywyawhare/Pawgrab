from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from pawgrab.engine.access import normalize_domain

Domains = Annotated[list[Annotated[str, AfterValidator(normalize_domain)]], Field(max_length=200)]


class CreateKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="Label that tells the keys apart")
    scopes: list[str] = Field(default=[], max_length=50, description="Endpoint groups the key may use, e.g. ['scrape']. Empty means every group that is not reserved for the admin")
    allowed_domains: Domains = Field(default=[], description="The key may only read these domains and their subdomains. Empty means any")
    blocked_domains: Domains = Field(default=[], description="The key may never read these domains or their subdomains")
    rate_limit_rpm: int | None = Field(default=None, ge=1, le=100_000, description="Requests per minute; the server default applies when unset")
    max_concurrency: int | None = Field(default=None, ge=1, le=1000, description="Requests in progress at once, and pages its jobs scrape at once in each worker")
    expires_in_days: float | None = Field(default=None, gt=0, le=3650, description="Days until the key stops working. Unset means never")


class KeyInfo(BaseModel):
    id: str
    name: str
    scopes: list[str] = Field(default=[], description="Empty means every group that is not reserved for the admin")
    allowed_domains: list[str] = []
    blocked_domains: list[str] = []
    rate_limit_rpm: int | None = None
    max_concurrency: int | None = None
    created_at: int
    expires_at: int | None = None
    expired: bool = False


class CreateKeyResponse(KeyInfo):
    key: str = Field(description="The API key. It is shown only here and cannot be read back")
    webhook_secret: str | None = Field(default=None, description="Secret that signs this key's webhooks, when the server signs them")


class KeyListResponse(BaseModel):
    keys: list[KeyInfo]
    total: int
    available_scopes: list[str] = Field(description="Scopes a key can be given on this server")


class ActivityEntry(BaseModel):
    request_id: str
    timestamp: float = Field(description="Unix time at which the request finished")
    method: str
    endpoint: str = Field(description="Route template, e.g. /crawl/{job_id}")
    status: int
    duration_ms: float
    key_id: str | None = Field(default=None, description="Managed key that made the request, 'admin' for the admin key, or null on an open server")
    target_hosts: list[str] = Field(default=[], description="Hosts the request read or was refused, redirects included; at most 10")
    cache_hit: bool = False
    tags: list[str] = []


class ActivityResponse(BaseModel):
    requests: list[ActivityEntry]
    total: int
    page: int
    limit: int
    has_next: bool


class QueueStatus(BaseModel):
    worker_running: bool = Field(description="Whether a worker reported in during the last three minutes")
    waiting: int | None = Field(default=None, description="Entries in the whole queue; only the admin sees it")
    jobs: dict[str, dict[str, int]] = Field(description="Number of the 500 newest jobs of each type in each status")
