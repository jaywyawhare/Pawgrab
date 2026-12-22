from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from urllib.parse import urlsplit

import orjson
import structlog
from curl_cffi.requests import AsyncSession

from pawgrab.config import settings
from pawgrab.utils.url_safety import SSRFError, assert_public_peer, assert_public_url

logger = structlog.get_logger()


def _signature(message: bytes) -> str:
    return "sha256=" + hmac.new(settings.webhook_secret.encode(), message, hashlib.sha256).hexdigest()


async def send_webhook(
    webhook_url: str,
    *,
    job_id: str,
    job_type: str,
    status: str,
    pages_scraped: int = 0,
    total_pages: int | None = None,
    error: str | None = None,
) -> bool:
    """POST a job's outcome to its webhook, signed if a secret is set, with retries.

    @return bool - whether the receiver accepted it
    """
    target = urlsplit(webhook_url).hostname or "invalid"

    payload = {
        "job_id": job_id,
        "job_type": job_type,
        "status": status,
        "pages_scraped": pages_scraped,
        "total_pages": total_pages,
        "error": error,
    }

    body = orjson.dumps(payload)
    headers = {"Content-Type": "application/json"}

    max_attempts = settings.webhook_retries + 1
    for attempt in range(1, max_attempts + 1):
        if settings.webhook_secret:
            timestamp = str(int(time.time()))
            headers["X-Pawgrab-Timestamp"] = timestamp
            headers["X-Pawgrab-Signature-V2"] = _signature(f"{timestamp}.".encode() + body)
            headers["X-Pawgrab-Signature"] = _signature(body)
        try:
            await assert_public_url(webhook_url)
            async with AsyncSession() as session:
                resp = await session.post(
                    webhook_url,
                    data=body,
                    headers=dict(headers),
                    timeout=settings.webhook_timeout,
                    allow_redirects=False,
                )
            assert_public_peer(getattr(resp, "primary_ip", None), webhook_url)
            if 200 <= resp.status_code < 300:
                logger.info(
                    "webhook_sent",
                    url=target,
                    job_id=job_id,
                    status_code=resp.status_code,
                    attempt=attempt,
                )
                return True
            logger.warning(
                "webhook_bad_status",
                url=target,
                job_id=job_id,
                status_code=resp.status_code,
                attempt=attempt,
            )
            if 300 <= resp.status_code < 500 and resp.status_code not in (408, 425, 429):
                return False
        except SSRFError:
            logger.warning("webhook_blocked_ssrf", url=target, job_id=job_id)
            return False
        except Exception as exc:
            logger.warning(
                "webhook_failed",
                url=target,
                job_id=job_id,
                error=str(exc),
                attempt=attempt,
            )

        if attempt < max_attempts:
            await asyncio.sleep(2**attempt)

    return False
