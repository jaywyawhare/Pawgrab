from __future__ import annotations

from pydantic import BaseModel, Field, HttpUrl, model_validator

from pawgrab.models.common import OutputFormat
from pawgrab.models.interact import InteractRequest
from pawgrab.models.profile import ProfileName


class CreateBrowserSessionRequest(BaseModel):
    url: HttpUrl | None = Field(default=None, description="Page to open first; without it the session starts blank")
    formats: list[OutputFormat] = Field(default=[OutputFormat.MARKDOWN], description="How to return the first page")
    timeout: int = Field(default=30_000, ge=1_000, le=120_000, description="Milliseconds to load the first page")
    ttl: int | None = Field(default=None, ge=30, le=86_400, description="Seconds until the session ends however busy it is, capped by PAWGRAB_LIVE_SESSION_MAX_LIFETIME")
    idle_ttl: int | None = Field(default=None, ge=10, le=3_600, description="Seconds without a request until the session ends; defaults to PAWGRAB_LIVE_SESSION_TTL")
    profile: ProfileName | None = Field(default=None, description="Saved browser profile to start from")
    save_profile: bool = Field(default=False, description="Save cookies and local storage to the profile when the session ends; one saving session per profile")

    @model_validator(mode="after")
    def _check_profile(self):
        if self.save_profile and not self.profile:
            raise ValueError("save_profile requires 'profile'")
        return self


class BrowserSessionInfo(BaseModel):
    id: str
    current_url: str = ""
    created_at: int
    last_used_at: int
    expires_at: int = Field(description="Unix time at which the session ends however busy it is")
    idle_ttl: int = Field(description="Seconds without a request until the session ends")
    busy: bool = False
    profile: str | None = None
    save_profile: bool = False


class BrowserSessionList(BaseModel):
    sessions: list[BrowserSessionInfo]
    total: int
    limit: int = Field(description="Most sessions that can be open at once")


class BrowserSessionPage(BaseModel):
    success: bool = True
    id: str
    title: str = ""
    current_url: str = ""
    markdown: str | None = None
    html: str | None = None
    text: str | None = None
    expires_at: int
    screenshot_url: str


class SessionInteractRequest(InteractRequest):
    url: HttpUrl | None = Field(default=None, description="Page to open before the actions or prompt run")


class SessionInteractResponse(BrowserSessionPage):
    action_warnings: list[str] = Field(default_factory=list)
    planned_actions: list[dict] = Field(default_factory=list, description="Actions the LLM chose (mode=ai)")
