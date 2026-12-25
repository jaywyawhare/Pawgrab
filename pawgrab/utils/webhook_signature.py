from __future__ import annotations

import hashlib
import hmac
import time


def sign_webhook(body: bytes, timestamp: str, secret: str) -> str:
    """Signature of a webhook body sent at a Unix time."""
    return "sha256=" + hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def verify_webhook(body: bytes, timestamp: str | None, signature: str | None, secret: str, *, tolerance: int = 300) -> bool:
    """Whether a received webhook is genuine and recent.

    @param body bytes - raw request body, before any JSON parsing
    @param timestamp str - X-Pawgrab-Timestamp header
    @param signature str - X-Pawgrab-Signature header
    @param tolerance int - seconds the timestamp may differ from now
    """
    if not secret or not signature or not timestamp or not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 12:
        return False
    if abs(time.time() - int(timestamp)) > tolerance:
        return False
    return hmac.compare_digest(sign_webhook(body, timestamp, secret).encode(), signature.encode())
