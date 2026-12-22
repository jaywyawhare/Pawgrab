from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from pawgrab.dependencies import try_browser_pool
from pawgrab.engine.analytics import usage_tracker
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.queue.manager import get_dead_letters
from pawgrab.utils.auth import client_key as caller_key

router = APIRouter(tags=["Metrics"])


@router.get("/metrics", response_class=PlainTextResponse)
async def prometheus_metrics():
    """Prometheus-compatible metrics endpoint."""
    return metrics.to_prometheus()


@router.get("/metrics.json")
async def json_metrics():
    """JSON metrics for dashboards and monitoring."""
    return metrics.to_dict()


@router.get("/metrics/browser-pool")
async def browser_pool_metrics():
    pool = await try_browser_pool()
    if pool is None:
        return {"status": "unavailable", "message": "Browser pool not initialized"}
    return pool.stats()


@router.get("/dead-letters")
async def dead_letters(limit: int = 100):
    """List terminally-failed jobs captured in the dead-letter queue."""
    limit = max(1, min(limit, 1000))
    entries = await get_dead_letters(limit=limit)
    return {"dead_letters": entries, "count": len(entries)}


@router.get("/usage")
async def usage_summary():
    """Get aggregate usage analytics."""
    return usage_tracker.get_summary()


@router.get("/usage/{client_key}")
async def client_usage(client_key: str, request: Request):
    """Get the caller's own usage analytics. The path key must match the one derived from their credentials."""
    if client_key != caller_key(request):
        raise PawgrabError(
            status_code=403,
            code=ErrorCode.INVALID_API_KEY,
            message="You may only read your own usage analytics",
        )
    return usage_tracker.get_usage(client_key)
