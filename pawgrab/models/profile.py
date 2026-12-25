from __future__ import annotations

import ipaddress
import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, ValidationError, field_validator, model_validator

ProfileName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
_MAX_COOKIE_BYTES = 4096
_MAX_EXPIRES = 253_402_300_799
_COOKIE_NAME_RE = re.compile(r"^[^\x00-\x20\x7f;,=]+$")
_COOKIE_TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f;]*$")
_DOMAIN_RE = re.compile(r"^\.?[a-z0-9_-]+(\.[a-z0-9_-]+)+$")
_ORIGIN = TypeAdapter(HttpUrl)
_IP_LIKE_RE = re.compile(r"\.(\d+|0x[0-9a-f]*)$")


class ProfileCookie(BaseModel):
    name: str = Field(min_length=1, max_length=1024)
    value: str = Field(max_length=4096)
    domain: str = Field(max_length=255, description="Host that gets the cookie; a leading dot includes its subdomains")
    path: str = Field(default="/", max_length=1024, pattern=r"^/")
    expires: float = Field(default=-1, le=_MAX_EXPIRES, allow_inf_nan=False, description="Unix time in seconds; -1 keeps the cookie until the profile is deleted")
    http_only: bool = False
    secure: bool = False
    same_site: Literal["Strict", "Lax", "None"] = "Lax"

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _COOKIE_NAME_RE.match(v):
            raise ValueError("not a valid cookie name")
        return v

    @field_validator("value", "path")
    @classmethod
    def _check_text(cls, v: str) -> str:
        if not _COOKIE_TEXT_RE.match(v):
            raise ValueError("must not contain ';' or control characters")
        if v != v.strip(" "):
            raise ValueError("must not start or end with a space")
        return v

    @field_validator("domain")
    @classmethod
    def _check_domain(cls, v: str) -> str:
        v = v.lower()
        if v != "localhost" and not _DOMAIN_RE.match(v):
            raise ValueError("must be a host name such as 'example.com' or '.example.com'")
        if _IP_LIKE_RE.search(v):
            try:
                ipaddress.IPv4Address(v.removeprefix("."))
            except ValueError:
                raise ValueError("not a valid IP address") from None
        return v

    @model_validator(mode="after")
    def _check_fields(self):
        if self.same_site == "None" and not self.secure:
            raise ValueError("same_site 'None' requires secure")
        if len(self.name.encode()) + len(self.value.encode()) > _MAX_COOKIE_BYTES:
            raise ValueError(f"name and value are longer than {_MAX_COOKIE_BYTES} bytes")
        prefix = self.name.lower()
        if prefix.startswith(("__secure-", "__host-", "__http-")) and not self.secure:
            raise ValueError(f"a cookie named '{self.name[:9]}...' requires secure")
        if prefix.startswith(("__http-", "__host-http-")) and not self.http_only:
            raise ValueError(f"a cookie named '{self.name[:12]}...' requires http_only")
        if prefix.startswith("__host-") and (self.path != "/" or self.domain.startswith(".")):
            raise ValueError("a '__Host-' cookie requires path '/' and a domain without a leading dot")
        return self


class SaveProfileRequest(BaseModel):
    cookies: list[ProfileCookie] = Field(default_factory=list, max_length=1000)
    local_storage: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=100, description="Entries per origin: {'https://example.com': {'key': 'value'}}")
    description: str = Field(default="", max_length=500)

    @field_validator("local_storage")
    @classmethod
    def _check_origins(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        origins = {}
        for origin, items in v.items():
            try:
                url = _ORIGIN.validate_python(origin)
            except ValidationError:
                url = None
            if url is None or not url.port or url.username or url.password or url.path not in (None, "/") or url.query or url.fragment:
                raise ValueError(f"'{origin[:200]}' is not an origin such as 'https://example.com'")
            origins[str(url).rstrip("/")] = items
        return origins


class ProfileInfo(BaseModel):
    name: str
    description: str = ""
    domains: list[str] = Field(default_factory=list, description="Sites the profile holds cookies or local storage for")
    cookie_count: int = 0
    local_storage_count: int = Field(default=0, description="Local storage entries over all origins")
    size_bytes: int = 0
    encrypted: bool = Field(default=False, description="Whether the saved state is encrypted at rest")
    in_use: bool = Field(default=False, description="A live session or request is writing to the profile")
    created_at: int = 0
    saved_at: int = 0


class ProfileList(BaseModel):
    profiles: list[ProfileInfo]
    total: int
    page: int
    limit: int
    has_next: bool
