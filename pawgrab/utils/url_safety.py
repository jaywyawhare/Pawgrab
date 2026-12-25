from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse
from urllib.request import getproxies

import structlog

from pawgrab.config import settings
from pawgrab.engine import access, activity

logger = structlog.get_logger()
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_BLOCKED_SUFFIXES = (".internal", ".local", ".corp", ".home.arpa", ".localhost")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
REDIRECT_STATUS = (301, 302, 303, 307, 308)
_CREDENTIAL_HEADER_RE = re.compile(r"authorization|cookie|token|secret|api-?key|session|csrf|xsrf|(?:^|-)auth(?:-|$)", re.I)

_DNS_TIMEOUT_S = 5.0
_dns_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="pawgrab-dns")


class SSRFError(PermissionError):
    pass


class DomainNotAllowedError(SSRFError):
    pass


def redact_url_creds(url: str) -> str:
    """A URL without its credentials, for logs."""
    try:
        parsed = urlparse(url)
    except Exception:
        return "<url>"
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return f"{parsed.scheme}://{host}{parsed.path}"
    return url


def mask_url_password(url: str) -> str:
    """Hide the password in a URL but keep the user name, so entries stay recognisable."""
    return re.sub(r"(://[^:/@]*):.*@", r"\1:***@", url)


def host_matches(url: str, *domains: str) -> bool:
    """True when the URL's host equals, or is a subdomain of, any given domain."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return access.in_domains(host, domains)


def _ip_blocked(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address, or the IPv4 one embedded in it, is not public."""
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = addr.ipv4_mapped or addr.sixtofour
        if embedded is None and addr in _NAT64:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if embedded is not None:
            return _ip_blocked(embedded)
    return not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast or addr.is_unspecified


def is_safe_url(url: str, *, allow_private: bool | None = None) -> bool:
    """Check a URL by its text alone, without DNS.
    @param allow_private bool - overrides the setting
    """
    if allow_private is None:
        allow_private = settings.allow_private_urls
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if allow_private:
        return True
    hostname = parsed.hostname
    if not hostname:
        return False
    try:
        return not _ip_blocked(ipaddress.ip_address(hostname))
    except ValueError:
        lower = hostname.lower().rstrip(".")
        return lower not in _BLOCKED_HOSTNAMES and not lower.endswith(_BLOCKED_SUFFIXES)


async def _resolve(hostname: str) -> list[str]:
    """Resolve a hostname to its addresses off the event loop."""
    lookup = asyncio.get_running_loop().run_in_executor(_dns_executor, lambda: socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP))
    infos = await asyncio.wait_for(lookup, _DNS_TIMEOUT_S)
    return [info[4][0] for info in infos]


def assert_allowed_target(url: str) -> None:
    """Raise DomainNotAllowedError when the caller's API key may not read a URL."""
    activity.note_target(url)
    if not access.allows(url):
        raise DomainNotAllowedError(f"Domain not allowed for this API key: {urlparse(url).hostname}")


async def assert_public_url(url: str, *, target: bool = True) -> None:
    """Raise SSRFError for a URL that is not HTTP or leads to a private address; failed lookups pass.
    @param target bool - False for a request the caller did not aim, which the domain limits of its key do not cover
    """
    if target:
        assert_allowed_target(url)
    guarded = guards_private_addresses()
    if not is_safe_url(url, allow_private=not guarded):
        raise SSRFError(f"URL blocked (private/internal/non-HTTP target): {url}")
    if not guarded:
        return
    hostname = urlparse(url).hostname
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass
    try:
        addresses = await _resolve(hostname)
    except Exception as exc:
        logger.debug("ssrf_dns_resolve_failed", host=hostname, error=str(exc))
        return
    _reject_private(addresses, url)


def _reject_private(addresses: list[str], target: str) -> None:
    for raw in addresses:
        try:
            addr = ipaddress.ip_address(raw.split("%")[0])
        except ValueError:
            continue
        if _ip_blocked(addr):
            raise SSRFError(f"URL resolves to a private/internal address ({raw}): {target}")


def guards_private_addresses() -> bool:
    """Whether the settings keep requests away from private addresses."""
    return settings.ssrf_protection and not settings.allow_private_urls


async def resolve_public(hostname: str) -> list[str]:
    """Checked addresses of a host, for a caller that connects to them itself; failed lookups raise."""
    if guards_private_addresses() and not is_safe_url(f"http://[{hostname}]" if ":" in hostname else f"http://{hostname}", allow_private=False):
        raise SSRFError(f"Host is private/internal: {hostname}")
    try:
        found = await _resolve(hostname)
    except TimeoutError:
        found = await _resolve(hostname)
    addresses = list(dict.fromkeys(found))
    if guards_private_addresses():
        _reject_private(addresses, hostname)
    return addresses


async def pinned_addresses(url: str) -> list[str]:
    """Curl RESOLVE entries that hold a connection to the addresses checked here, so that a second DNS answer cannot lead elsewhere; raises like resolve_public."""
    parts = urlparse(url)
    if not guards_private_addresses() or _uses_system_proxy():
        return []
    host = parts.hostname or ""
    addresses = [f"[{address}]" if ":" in address else address for address in await resolve_public(host)]
    return [f"{host}:{parts.port or (443 if parts.scheme == 'https' else 80)}:{','.join(addresses)}"]


def _uses_system_proxy() -> bool:
    proxies = getproxies()
    return any(proxies.get(k) for k in ("http", "https", "all"))


def assert_public_peer(ip: str | None, url: str) -> None:
    """Raise SSRFError when a response came from a private address, unless a system proxy is the peer."""
    if not isinstance(ip, str) or not ip or not guards_private_addresses():
        return
    try:
        addr = ipaddress.ip_address(ip.split("%")[0].strip("[]"))
    except ValueError:
        return
    if _ip_blocked(addr) and not _uses_system_proxy():
        raise SSRFError(f"URL connected to a private/internal address ({ip}): {url}")


async def get_public(session, url: str, *, target: bool = True, **kwargs):
    """``session.get`` that validates the target and every redirect hop.
    @param target bool - False for a request the caller did not aim, as in assert_public_url
    """
    current = url
    resp = None
    for _ in range(settings.max_redirects + 1):
        await assert_public_url(current, target=target)
        resp = await session.get(current, allow_redirects=False, **kwargs)
        assert_public_peer(getattr(resp, "primary_ip", None), current)
        location = resp.headers.get("location")
        if resp.status_code not in REDIRECT_STATUS or not location:
            break
        current = urljoin(current, location)
    return resp


_SECOND_LEVEL = frozenset({"ac", "co", "com", "edu", "gob", "gov", "go", "gouv", "mil", "ne", "net", "nom", "or", "org"})


def site_of(host: str) -> str:
    """Registrable domain of a host, approximated without the public suffix list."""
    host = (host or "").lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    parts = host.split(".")
    keep = 3 if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL else 2
    return ".".join(parts[-keep:])


def is_credential_header(name: str) -> bool:
    """Whether a header is likely to carry a secret meant only for the requested site."""
    return bool(_CREDENTIAL_HEADER_RE.search(name))


def without_credentials(headers: dict[str, str] | None) -> dict[str, str]:
    """The headers without those that carry a secret for the requested site."""
    return {k: v for k, v in (headers or {}).items() if not is_credential_header(k)}


def shares_credentials(origin: str, target: str) -> bool:
    """Whether credentials for *origin* may go to *target*: same host and port, never HTTPS to HTTP."""
    a, b = urlparse(origin), urlparse(target)
    if a.scheme == "https" and b.scheme != "https":
        return False
    defaults = {"http": 80, "https": 443}
    port_a, port_b = a.port or defaults.get(a.scheme), b.port or defaults.get(b.scheme)
    same_port = port_a == port_b or (port_a, port_b) == (80, 443)
    return same_port and (a.hostname or "").removeprefix("www.") == (b.hostname or "").removeprefix("www.")
