import orjson
from pydantic import BaseModel, Field, model_validator

_MAX_SESSION_BYTES = 1_000_000


class _SessionInput(BaseModel):
    @model_validator(mode="after")
    def _check_size(self):
        if len(orjson.dumps(self.model_dump())) > _MAX_SESSION_BYTES:
            raise ValueError(f"session data is larger than {_MAX_SESSION_BYTES} bytes")
        return self


class CreateSessionRequest(_SessionInput):
    ttl: int = Field(default=3600, ge=60, le=86400, description="Session TTL in seconds (default 1 hour)")
    cookies: dict[str, str] | None = Field(default=None, description="Initial cookies to set")
    headers: dict[str, str] | None = Field(default=None, description="Persistent headers for all requests in this session")


class CreateSessionResponse(BaseModel):
    success: bool = True
    session_id: str


class SessionInfo(BaseModel):
    session_id: str
    cookies: dict = Field(default_factory=dict)
    local_storage: dict = Field(default_factory=dict)
    headers: dict = Field(default_factory=dict)
    created_at: int = 0
    last_used: int = 0


class UpdateSessionRequest(_SessionInput):
    cookies: dict[str, str] | None = Field(default=None, description="Cookies to merge into session")
    local_storage: dict | None = Field(default=None, description="Local storage data to set")
    headers: dict[str, str] | None = Field(default=None, description="Headers to update")
