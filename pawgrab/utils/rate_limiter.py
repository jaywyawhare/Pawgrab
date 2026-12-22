from __future__ import annotations

from collections import OrderedDict

from aiolimiter import AsyncLimiter

from pawgrab.config import settings
from pawgrab.utils.url import get_domain
from pawgrab.utils.url_safety import assert_public_url

_MAX_DOMAINS = 1000
_limiters: OrderedDict[str, AsyncLimiter] = OrderedDict()


def get_limiter(url: str) -> AsyncLimiter:
    """The rate limiter of the URL's domain."""
    domain = get_domain(url)
    if domain in _limiters:
        _limiters.move_to_end(domain)
        return _limiters[domain]

    while len(_limiters) >= _MAX_DOMAINS:
        _limiters.popitem(last=False)

    _limiters[domain] = AsyncLimiter(settings.rate_limit_rpm, 60)
    return _limiters[domain]


async def wait_for_slot(url: str) -> None:
    """Wait until the URL's domain may be requested again."""
    await get_limiter(url).acquire()


async def guard_url(url: str) -> None:
    """Check a target against private addresses and robots.txt, then wait for a rate-limit slot."""
    from pawgrab.engine.robots import is_allowed

    await assert_public_url(url)
    if not await is_allowed(url):
        raise PermissionError(f"URL blocked by robots.txt: {url}")
    await wait_for_slot(url)
