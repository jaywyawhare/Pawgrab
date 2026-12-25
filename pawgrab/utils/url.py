from functools import lru_cache
from urllib.parse import urljoin, urlparse

MAX_URL_CHARS = 2_083


@lru_cache(maxsize=512)
def get_domain(url: str) -> str:
    """Host and port of a URL."""
    return urlparse(url).netloc


@lru_cache(maxsize=512)
def get_base_url(url: str) -> str:
    """Scheme and host of a URL."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def resolve_url(base: str, href: str) -> str:
    """Make a possibly relative URL absolute."""
    return urljoin(base, href)
