from __future__ import annotations

import hashlib

import orjson
import structlog
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import ErrorResponse
from pawgrab.queue import manager

logger = structlog.get_logger()
IDEMPOTENT_PATHS = {"/crawl", "/batch/scrape", "/batch/extract", "/v2/crawl", "/v2/batch/scrape"}
_CACHE_TTL = 86400
_INFLIGHT_TTL = 300
_MAX_KEY_LENGTH = 255


def _refusal(request: Request, status: int, message: str) -> JSONResponse:
    body = ErrorResponse(error=message, code=ErrorCode.VALIDATION_ERROR.value, request_id=getattr(request.state, "request_id", None))
    return JSONResponse(status_code=status, content=body.model_dump(), headers={"X-Idempotency-Replay": "false"})


async def _claim(redis, cache_key: str, body_hash: str) -> dict | None:
    """Claim an idempotency key for this request.

    @return dict - the earlier request's record, or None if the key was free
    """
    pending = orjson.dumps({"state": "in_progress", "body_hash": body_hash}).decode()
    while not await redis.set(cache_key, pending, nx=True, ex=_INFLIGHT_TTL):
        if cached := await redis.get(cache_key):
            return orjson.loads(cached)
    return None


class IdempotencyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method != "POST" or request.scope["path"] not in IDEMPOTENT_PATHS:
            return await call_next(request)
        idem_key = request.headers.get("Idempotency-Key") or request.headers.get("x-idempotency-key")
        if not idem_key:
            return await call_next(request)
        if len(idem_key) > _MAX_KEY_LENGTH:
            return _refusal(request, 400, f"Idempotency-Key is longer than {_MAX_KEY_LENGTH} characters")

        auth = request.headers.get("Authorization", "")
        if auth:
            client_id = hashlib.sha256(auth.encode()).hexdigest()[:16]
        else:
            client_id = request.client.host if request.client else "anon"
        cache_key = f"pawgrab:idempotency:{request.scope['path']}:{client_id}:{idem_key}"
        body_hash = hashlib.sha256(await request.body()).hexdigest()[:16]
        try:
            redis = await manager.get_redis()
            earlier = await _claim(redis, cache_key, body_hash)
        except Exception as exc:
            logger.warning("idempotency_unavailable", error=str(exc))
            return await call_next(request)

        if earlier is not None:
            if earlier.get("body_hash") and earlier["body_hash"] != body_hash:
                return _refusal(request, 422, "Idempotency-Key reused with a different request body")
            if earlier.get("state") == "in_progress":
                return _refusal(request, 409, "A request with this Idempotency-Key is still in progress")
            return JSONResponse(
                status_code=earlier.get("status_code", 202),
                content=earlier.get("body"),
                headers={"X-Idempotency-Replay": "true"},
            )

        async def release() -> None:
            try:
                await redis.delete(cache_key)
            except Exception as exc:
                logger.warning("idempotency_release_failed", error=str(exc))

        try:
            response = await call_next(request)
            body = b"".join([chunk.encode() if isinstance(chunk, str) else chunk async for chunk in response.body_iterator])
        except Exception:
            await release()
            raise
        if 200 <= response.status_code < 300:
            try:
                record = {"state": "done", "body_hash": body_hash, "status_code": response.status_code, "body": orjson.loads(body)}
                await redis.set(cache_key, orjson.dumps(record).decode(), ex=_CACHE_TTL)
            except Exception as exc:
                logger.warning("idempotency_cache_failed", error=str(exc))
        else:
            await release()
        return Response(content=body, status_code=response.status_code, headers=dict(response.headers), media_type=response.media_type)
