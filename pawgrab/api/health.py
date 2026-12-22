import asyncio

from fastapi import APIRouter, Response

from pawgrab import dependencies
from pawgrab._version import __version__
from pawgrab.config import settings
from pawgrab.engine.diagnostics import run_diagnostics
from pawgrab.engine.dispatcher import _get_memory_percent
from pawgrab.queue import manager

router = APIRouter(tags=["Health"])


def _redis_expected() -> bool:
    """Whether the operator set a Redis URL."""
    return bool(settings.redis_url) and "redis_url" in settings.model_fields_set


@router.get("/health", responses={503: {"description": "Unhealthy: the configured Redis is unreachable"}})
async def health(response: Response):
    """Returns status (ok/degraded/unhealthy) with per-component checks; unhealthy is a 503."""
    checks: dict[str, str] = {"api": "ok"}

    try:
        redis = await manager.get_redis()
        await asyncio.wait_for(redis.ping(), timeout=3.0)
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "unavailable"

    try:
        await dependencies.get_browser_pool()
        checks["browser_pool"] = "ok"
    except Exception:
        checks["browser_pool"] = "unavailable"

    try:
        checks["memory"] = f"{round(_get_memory_percent(), 1)}%"
    except Exception:
        checks["memory"] = "unknown"

    if checks["redis"] != "ok" and _redis_expected():
        status = "unhealthy"
        response.status_code = 503
    elif checks["redis"] != "ok" or checks["browser_pool"] != "ok":
        status = "degraded"
    else:
        status = "ok"

    return {"status": status, "version": __version__, "checks": checks}


@router.get("/status")
async def status():
    """Lightweight liveness probe: service name and version, always ok."""
    return {"status": "ok", "version": __version__, "service": "pawgrab"}


@router.get("/health/capabilities")
async def capabilities():
    """Per-capability readiness (llm, captcha, proxies, search, storage, browser, fetch)."""
    return run_diagnostics()
