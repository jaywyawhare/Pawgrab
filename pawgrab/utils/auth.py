from __future__ import annotations

import hashlib
import hmac

from fastapi import Request

from pawgrab.config import settings


def bearer_token(request: Request) -> str:
    """The API key sent in the Authorization header, or an empty string."""
    value = request.headers.get("Authorization", "").strip()
    return value[7:].strip() if value[:7].lower() == "bearer " else value


def is_api_key(token: str) -> bool:
    """Compare with the configured key in constant time."""
    return bool(settings.api_key) and hmac.compare_digest(token.encode(), settings.api_key.encode())


def client_key(request: Request) -> str:
    """Stable, non-reversible id for the caller, used to group usage statistics."""
    token = bearer_token(request)
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else "anonymous"
