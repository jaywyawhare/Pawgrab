from __future__ import annotations

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from pawgrab._version import __version__
from pawgrab.api import activity as activity_api
from pawgrab.api import (
    agent,
    agent_jobs,
    answer,
    batch,
    browser_sessions,
    crawl,
    documents,
    health,
    index,
    interact,
    job_results,
    keys,
    map,
    monitors,
    papers,
    parse,
    product,
    profiles,
    proxy,
    reader,
    schedule,
    scrape,
    search,
    session,
    shortcuts,
    sites,
    webhooks,
)
from pawgrab.api import brand as brand_api
from pawgrab.api import metrics as metrics_api
from pawgrab.config import settings
from pawgrab.dependencies import shutdown_browser_pool, shutdown_proxy_pool
from pawgrab.engine import activity, analytics, live_session, plugins
from pawgrab.engine.fetcher import close_sessions
from pawgrab.engine.metrics import metrics
from pawgrab.engine.storage import drain
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.middleware.access import KeyAccessMiddleware, require_scope
from pawgrab.middleware.body_limit import BodySizeLimitMiddleware
from pawgrab.middleware.idempotency import IdempotencyMiddleware
from pawgrab.middleware.rate_limit import APIRateLimitMiddleware
from pawgrab.models.common import ErrorResponse
from pawgrab.queue.manager import close_redis
from pawgrab.utils.auth import bearer_token, client_key, error_response, is_api_key, log_path
from pawgrab.utils.url_safety import DomainNotAllowedError

_debug = settings.log_level.lower() == "debug"
structlog.configure(
    wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO)),
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        *(
            [structlog.dev.ConsoleRenderer()]
            if _debug
            else [structlog.processors.TimeStamper(fmt="iso"), structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
        ),
    ],
)
logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Load plugins at startup, and release pools, sessions and Redis on exit."""
    logger.info("pawgrab_starting", version=__version__)
    if not settings.api_key and not settings.allow_unauthenticated:
        logger.warning("authentication_disabled", hint="Set PAWGRAB_API_KEY unless this server is only reachable from this machine")
    plugins.load_plugins_from_config()
    metrics.start()
    yield
    logger.info("pawgrab_shutting_down")
    await live_session.close_all()
    await shutdown_proxy_pool()
    await shutdown_browser_pool()
    await close_sessions()
    await drain()
    await metrics.stop()
    await close_redis()
    logger.info("pawgrab_stopped")


_STATUS_TO_CODE = {
    400: ErrorCode.VALIDATION_ERROR,
    401: ErrorCode.INVALID_API_KEY,
    403: ErrorCode.ROBOTS_BLOCKED,
    404: ErrorCode.RESOURCE_NOT_FOUND,
    429: ErrorCode.RATE_LIMITED,
    502: ErrorCode.FETCH_FAILED,
    503: ErrorCode.QUEUE_UNAVAILABLE,
    504: ErrorCode.TIMEOUT,
}
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        """Give the request an ID, and log and count it."""
        client_id = request.headers.get("X-Request-ID", "")
        request_id = client_id if _REQUEST_ID_RE.match(client_id) else uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        notes = activity.begin()
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error("unhandled_error", path=log_path(request), error=str(exc), exc_info=exc)
            response = error_response(request, 500, ErrorCode.INTERNAL_ERROR, "Internal server error")
        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        metrics.request_duration.observe(duration_ms / 1000)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        managed = getattr(request.state, "api_key", None)
        client = client_key(request) if managed or is_api_key(bearer_token(request)) else "anonymous"
        content_length = int(response.headers.get("content-length", "0") or "0")
        is_error = response.status_code >= 400
        analytics.usage_tracker.record_request(client, route, response_size=content_length, is_error=is_error)
        if route != "unmatched" and response.status_code != 401 and request.scope["path"] not in APIKeyMiddleware.SKIP_PATHS:
            activity.record(
                {
                    "request_id": request_id,
                    "method": request.method,
                    "endpoint": route,
                    "status": response.status_code,
                    "duration_ms": duration_ms,
                    "key_id": managed.id if managed else "admin" if client != "anonymous" else None,
                    "tags": activity.parse_tags(request.headers.get("X-Pawgrab-Tags", "")),
                    **notes,
                }
            )
        response.headers["X-Request-ID"] = request_id
        response.headers["X-API-Version"] = __version__
        response.headers["X-Response-Time"] = f"{duration_ms}ms"
        if request.scope["path"] not in APIKeyMiddleware.SKIP_PATHS:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "Authorization"
        logger.info(
            "request_completed",
            method=request.method,
            path=route if route.startswith(("/r/", "/s/")) else request.scope["path"],
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response


class APIKeyMiddleware(BaseHTTPMiddleware):
    SKIP_PATHS = {"/health", "/status", "/dashboard", "/docs", "/openapi.json", "/redoc"}

    async def dispatch(self, request: Request, call_next):
        """Require the API key, except on public paths and open deployments."""
        if not settings.api_key:
            return await call_next(request)
        if request.scope["path"] in self.SKIP_PATHS or is_api_key(bearer_token(request)) or getattr(request.state, "api_key", None):
            return await call_next(request)
        return error_response(request, 401, ErrorCode.INVALID_API_KEY, "Invalid or missing API key")


EXPOSED_HEADERS = [
    "Retry-After",
    "X-Idempotency-Replay",
    "X-Job-Status",
    "X-Logo-Background",
    "X-Logo-Source",
    "X-Logo-Type",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-Request-ID",
    "X-Total-Results",
]


def create_app() -> FastAPI:
    """Build the FastAPI app: middleware stack, error handlers, and routers."""
    app = FastAPI(
        title="Pawgrab",
        description="Fast, stealth web scraping API with content extraction, crawling, structured data extraction, and search capabilities.",
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(require_scope)],
        responses={422: {"model": ErrorResponse, "description": "Invalid request"}},
    )

    @app.exception_handler(DomainNotAllowedError)
    async def domain_not_allowed_handler(request: Request, exc: DomainNotAllowedError):
        return error_response(request, 403, ErrorCode.DOMAIN_NOT_ALLOWED, str(exc))

    @app.exception_handler(PawgrabError)
    async def pawgrab_error_handler(request: Request, exc: PawgrabError):
        """Report an error, or the refused domain that an endpoint turned into one."""
        if isinstance(exc.__context__, DomainNotAllowedError):
            return await domain_not_allowed_handler(request, exc.__context__)
        return error_response(request, exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RedisError)
    async def redis_error_handler(request: Request, exc: RedisError):
        """Report a Redis outage as the queue being unavailable."""
        logger.error("redis_unavailable", path=log_path(request), error=str(exc))
        return await pawgrab_error_handler(request, PawgrabError.queue_unavailable())

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        fallback = ErrorCode.VALIDATION_ERROR if exc.status_code < 500 else ErrorCode.INTERNAL_ERROR
        return error_response(request, exc.status_code, _STATUS_TO_CODE.get(exc.status_code, fallback), str(exc.detail), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        """Join all validation failures into one details string."""
        errors = exc.errors()
        fields = [f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in errors if len(e["loc"]) > 1]
        details = "; ".join(fields) or "; ".join(e["msg"] for e in errors)
        return error_response(request, 422, ErrorCode.VALIDATION_ERROR, "Validation error", details)

    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
    if settings.api_key:
        app.add_middleware(APIKeyMiddleware)
    app.add_middleware(APIRateLimitMiddleware, rpm=settings.api_rate_limit_rpm)
    if settings.api_key:
        app.add_middleware(KeyAccessMiddleware, public_paths=APIKeyMiddleware.SKIP_PATHS)
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    cors_origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
    if not cors_origins and settings.allow_unauthenticated:
        cors_origins = ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=EXPOSED_HEADERS,
    )
    for module in (
        health,
        scrape,
        interact,
        crawl,
        agent,
        index,
        batch,
        job_results,
        map,
        search,
        parse,
        reader,
        proxy,
        session,
        metrics_api,
        schedule,
        monitors,
        brand_api,
        product,
        sites,
        answer,
        papers,
        documents,
        agent_jobs,
        browser_sessions,
        profiles,
        keys,
        activity_api,
        webhooks,
        shortcuts,
    ):
        app.include_router(module.router)
    package_dir = Path(__file__).resolve().parent
    dashboard_page = next((p for base in (package_dir, package_dir.parent) if (p := base / "dashboard" / "index.html").is_file()), None)
    if dashboard_page:

        @app.get("/dashboard", include_in_schema=False)
        async def dashboard():
            return FileResponse(dashboard_page)

    return app


app = create_app()
