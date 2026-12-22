from __future__ import annotations

import ipaddress
import time

import orjson
import structlog
from aiolimiter import AsyncLimiter
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from pawgrab.config import settings
from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import ErrorResponse
from pawgrab.utils.auth import bearer_token, is_api_key

logger = structlog.get_logger()
_SKIP_PATHS = {"/health", "/status", "/docs", "/openapi.json", "/redoc", "/metrics"}
_CLEANUP_INTERVAL = 600
_LIMITER_IDLE_TTL = 600


def _is_trusted(ip: str, trusted: str) -> bool:
    """Whether an address is in a comma-separated list of IPs and CIDR ranges."""
    try:
        addr = ipaddress.ip_address(ip)
        return any(addr in ipaddress.ip_network(entry.strip(), strict=False) for entry in trusted.split(",") if entry.strip())
    except ValueError:
        return False


class APIRateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, rpm: int = 600) -> None:
        super().__init__(app)
        self._rpm = rpm
        self._limiters: dict[str, tuple[AsyncLimiter, float]] = {}
        self._last_cleanup = time.monotonic()
        self._key_limits: dict[str, int] = {}
        self._load_key_limits()

    def _load_key_limits(self):
        """Load per-key rate limits from config."""
        if not settings.api_rate_limits:
            return
        try:
            limits = orjson.loads(settings.api_rate_limits)
        except orjson.JSONDecodeError:
            limits = None
        if not isinstance(limits, dict):
            logger.warning("api_rate_limits_ignored", reason="PAWGRAB_API_RATE_LIMITS must be a JSON object of key to requests per minute")
            return
        self._key_limits = {key: rpm for key, rpm in limits.items() if type(rpm) is int and rpm > 0}
        if len(self._key_limits) < len(limits):
            logger.warning("api_rate_limits_ignored", reason="limits must be positive integers", ignored=len(limits) - len(self._key_limits))

    def _get_client_key(self, request: Request) -> str:
        token = bearer_token(request)
        if token and (is_api_key(token) or token in self._key_limits):
            return f"key:{token}"

        trusted = settings.trusted_proxy_ips
        ip = request.client.host if request.client else "unknown"
        hops = [hop.strip() for hop in request.headers.get("X-Forwarded-For", "").split(",") if hop.strip()]
        while hops and trusted and _is_trusted(ip, trusted):
            ip = hops.pop()
        return f"ip:{ip}"

    async def _get_limiter(self, key: str) -> AsyncLimiter:
        now = time.monotonic()
        entry = self._limiters.get(key)
        limiter = entry[0] if entry else AsyncLimiter(self._key_limits.get(key[4:], self._rpm) if key.startswith("key:") else self._rpm, 60)
        self._limiters[key] = (limiter, now)
        if entry is None and now - self._last_cleanup > _CLEANUP_INTERVAL:
            self._last_cleanup = now
            self._limiters = {k: v for k, v in self._limiters.items() if now - v[1] <= _LIMITER_IDLE_TTL}
        return limiter

    async def dispatch(self, request: Request, call_next):
        if request.scope["path"] in _SKIP_PATHS:
            return await call_next(request)
        key = self._get_client_key(request)
        limiter = await self._get_limiter(key)
        limit = str(int(limiter.max_rate))
        if not limiter.has_capacity():
            return JSONResponse(
                status_code=429,
                content=ErrorResponse(
                    error="Rate limit exceeded",
                    code=ErrorCode.RATE_LIMITED.value,
                    details=f"Limit: {limit} requests per minute",
                    request_id=getattr(request.state, "request_id", None),
                ).model_dump(),
                headers={
                    "Retry-After": "60",
                    "X-RateLimit-Limit": limit,
                    "X-RateLimit-Remaining": "0",
                },
            )
        await limiter.acquire()
        remaining = max(0, int(limiter.max_rate - getattr(limiter, "_level", 0)))
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = limit
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
