from __future__ import annotations

import hashlib
import hmac

from fastapi import Request
from fastapi.responses import JSONResponse

from pawgrab.config import settings
from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import ErrorResponse


def bearer_token(request: Request) -> str:
    """The API key sent in the Authorization header, or an empty string."""
    value = request.headers.get("Authorization", "").strip()
    return value[7:].strip() if value[:7].lower() == "bearer " else value


def log_path(request: Request) -> str:
    """The request's path for logs, without the URL or query that shortcut paths carry."""
    path = request.scope["path"]
    return f"{path[:3]}..." if path.startswith(("/r/", "/s/")) else path


def error_response(request: Request, status: int, code: ErrorCode, message: str, details: str | None = None, headers=None) -> JSONResponse:
    """The standard error envelope."""
    body = ErrorResponse(error=message, code=code.value, details=details, request_id=getattr(request.state, "request_id", None))
    return JSONResponse(status_code=status, content=body.model_dump(), headers=headers)


def is_api_key(token: str) -> bool:
    """Compare with the configured key in constant time."""
    return bool(settings.api_key) and hmac.compare_digest(token.encode(), settings.api_key.encode())


def client_key(request: Request) -> str:
    """Stable, non-reversible id for the caller, used to group usage statistics."""
    token = bearer_token(request)
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else "anonymous"
