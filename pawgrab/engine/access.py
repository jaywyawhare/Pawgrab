from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit
from weakref import WeakValueDictionary

from pydantic_core import Url

_DOMAIN_RE = re.compile(r"^(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HOST_RE = re.compile(r"^[a-z0-9._:-]+$")
_DELIMITER_RE = re.compile(r"[/?#@:\\\s]")
_AMBIGUOUS_URL_RE = re.compile(r"[\\\x00-\x20]")


@dataclass(frozen=True)
class ApiKey:
    id: str
    name: str = ""
    scopes: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    rate_limit_rpm: int | None = None
    max_concurrency: int | None = None
    created_at: int = 0
    expires_at: int | None = None

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= time.time()

    @property
    def limits_domains(self) -> bool:
        return bool(self.allowed_domains or self.blocked_domains)

    def allows(self, url: str) -> bool:
        """Whether the key may read a URL. Hosts that parsers could disagree about are refused."""
        if not self.limits_domains:
            return True
        host = _host(url)
        if host is None or in_domains(host, self.blocked_domains):
            return False
        return not self.allowed_domains or in_domains(host, self.allowed_domains)


def _ascii(host: str) -> str:
    """A host in its lower-case ASCII form, encoded as request URLs are; unchanged if that is not possible."""
    host = host.strip().lower().rstrip(".")
    if host.isascii() or _DELIMITER_RE.search(host):
        return host
    try:
        return (Url(f"http://{host}/").host or host).rstrip(".")
    except ValueError:
        return host


def _host(url: str) -> str | None:
    if _AMBIGUOUS_URL_RE.search(url):
        return None
    try:
        host = _ascii(unquote(urlsplit(url).hostname or ""))
    except ValueError:
        return None
    return host if _HOST_RE.match(host) else None


def in_domains(host: str, domains: Iterable[str]) -> bool:
    """Whether a host equals, or is a subdomain of, any given domain."""
    return any(host == d or host.endswith("." + d) for d in domains)


def normalize_domain(value: str) -> str:
    """Canonical form of a domain rule, which covers its subdomains; raises ValueError for anything else."""
    domain = _ascii(value.strip().removeprefix("*."))
    if len(domain) > 253 or not _DOMAIN_RE.match(domain):
        raise ValueError(f"not a domain name: {value!r}")
    return domain


_current: ContextVar[ApiKey | None] = ContextVar("pawgrab_api_key", default=None)


def current() -> ApiKey | None:
    """The managed key this work runs for; None for the admin key and for open servers."""
    return _current.get()


@contextlib.contextmanager
def acting_as(key: ApiKey | None):
    """Run a block under a key's limits."""
    token = _current.set(key)
    try:
        yield
    finally:
        _current.reset(token)


def owner_id() -> str:
    """Id to store on what the caller creates; empty for the admin."""
    key = _current.get()
    return key.id if key else ""


def owns(owner: str | None) -> bool:
    """Whether the caller may see something created by *owner*."""
    key = _current.get()
    return key is None or key.id == owner


def allows(url: str) -> bool:
    """Whether the caller's key may read a URL."""
    key = _current.get()
    return key is None or key.allows(url)


def domain_limits() -> list | None:
    """The domain rules of the caller's key, or None if it has none."""
    key = _current.get()
    return [sorted(key.allowed_domains), sorted(key.blocked_domains)] if key and key.limits_domains else None


def private_name(name: str) -> str:
    """A storage name that no other key shares."""
    key = _current.get()
    return f"{key.id}|{name}" if key else name


_slots: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()


@contextlib.asynccontextmanager
async def page_slot():
    """Hold one of the pages that the caller's key may have open in this process."""
    key = _current.get()
    if key is None or not key.max_concurrency:
        yield
        return
    slot = _slots.get(key.id)
    if slot is None:
        slot = _slots[key.id] = asyncio.Semaphore(key.max_concurrency)
    async with slot:
        yield
