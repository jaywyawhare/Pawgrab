from __future__ import annotations

from fastapi.responses import JSONResponse

from pawgrab.config import settings
from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import ErrorResponse


class _BodyTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = settings.max_request_body_bytes
        declared = dict(scope["headers"]).get(b"content-length", b"")
        too_large = declared.isdigit() and int(declared) > limit
        received = 0

        async def counted():
            nonlocal received, too_large
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                too_large = True
                raise _BodyTooLargeError
            return message

        async def guarded(message):
            if not too_large:
                await send(message)

        if not too_large:
            try:
                await self.app(scope, counted, guarded)
            except Exception:
                if not too_large:
                    raise
        if too_large:
            body = ErrorResponse(error=f"Request body exceeds {limit} bytes", code=ErrorCode.VALIDATION_ERROR.value, request_id=scope.get("state", {}).get("request_id"))
            await JSONResponse(status_code=413, content=body.model_dump())(scope, receive, send)
