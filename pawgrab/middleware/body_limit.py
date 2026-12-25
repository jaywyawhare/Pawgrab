from __future__ import annotations

from fastapi import Request

from pawgrab.config import settings
from pawgrab.exceptions import ErrorCode
from pawgrab.utils.auth import error_response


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
            await error_response(Request(scope), 413, ErrorCode.VALIDATION_ERROR, f"Request body exceeds {limit} bytes")(scope, receive, send)
