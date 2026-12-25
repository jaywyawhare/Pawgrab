import contextlib

import structlog
from redis.exceptions import RedisError

from pawgrab.exceptions import PawgrabError
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()


@contextlib.contextmanager
def fetch_errors(event: str, timeout_ms: int, **context):
    """Turn a failure to read a page into the matching API error, logging the unexpected ones as *event*."""
    try:
        yield
    except (PawgrabError, RedisError):
        raise
    except SSRFError:
        raise PawgrabError.private_url() from None
    except PermissionError:
        raise PawgrabError.robots_blocked() from None
    except TimeoutError:
        raise PawgrabError.timeout(timeout_ms) from None
    except Exception as exc:
        logger.error(event, error=str(exc), **context)
        raise PawgrabError.fetch_failed(exc) from exc
