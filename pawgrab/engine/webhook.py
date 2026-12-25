from __future__ import annotations

import asyncio
import time
import uuid
from time import perf_counter
from urllib.parse import urlsplit

import orjson
import structlog
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from pawgrab.config import settings
from pawgrab.engine import access, api_keys, webhook_log
from pawgrab.models.common import WebhookEvent
from pawgrab.utils.url_safety import SSRFError, assert_public_peer, assert_public_url, pinned_addresses
from pawgrab.utils.webhook_signature import sign_webhook

logger = structlog.get_logger()
_MAX_BACKOFF_S = 30
_MAX_REPLY_BYTES = 1024 * 1024
_LATER_RETRIES_S = (300, 1800, 7200)
_PROGRESS_EVENTS = (WebhookEvent.STARTED, WebhookEvent.PAGE)


def _payload(*, job_id: str, job_type: str, status: str, pages_scraped: int = 0, total_pages: int | None = None, error: str | None = None) -> dict:
    return {"job_id": job_id, "job_type": job_type, "status": status, "pages_scraped": pages_scraped, "total_pages": total_pages, "error": error}


async def _attempt(url: str, payload: dict, owner: str, delivery_id: str) -> dict:
    """POST a payload once, signed if a secret is set.

    @return dict - the attempt, with whether it was accepted and whether another one could succeed
    """
    body = orjson.dumps(payload)
    now = int(time.time())
    headers = {"Content-Type": "application/json", "X-Webhook-Id": delivery_id}
    if secret := api_keys.webhook_secret(owner):
        headers["X-Pawgrab-Timestamp"] = str(now)
        headers["X-Pawgrab-Signature"] = sign_webhook(body, str(now), secret)
    started = perf_counter()
    code, error, retryable = None, None, True
    try:
        await assert_public_url(url, target=False)
        options = {CurlOpt.MAXFILESIZE_LARGE: _MAX_REPLY_BYTES}
        if pinned := await pinned_addresses(url):
            options[CurlOpt.RESOLVE] = pinned
        async with AsyncSession(curl_options=options) as session:
            resp = await session.post(url, data=body, headers=headers, timeout=settings.webhook_timeout, allow_redirects=False)
        assert_public_peer(getattr(resp, "primary_ip", None), url)
        code = resp.status_code
        retryable = code >= 500 or code in (408, 425, 429)
    except SSRFError:
        error, retryable = "blocked: the URL leads to a private address", False
    except Exception as exc:
        error = type(exc).__name__
    accepted = code is not None and 200 <= code < 300
    return {"at": now, "status_code": code, "error": error, "duration_ms": round((perf_counter() - started) * 1000, 1), "accepted": accepted, "retryable": retryable}


async def _send(url: str, payload: dict, owner: str, delivery_id: str, max_attempts: int) -> tuple[list[dict], bool, bool]:
    """Attempt a delivery with growing pauses until it is accepted or refused for good.

    @return tuple - (attempts made, whether it was accepted, whether a later attempt could succeed)
    """
    log = logger.bind(url=urlsplit(url).hostname or "invalid", job_id=payload.get("job_id") or payload.get("monitor_id"), delivery_id=delivery_id)
    attempts = []
    while True:
        outcome = await _attempt(url, payload, owner, delivery_id)
        accepted, retryable = outcome.pop("accepted"), outcome.pop("retryable")
        attempts.append(outcome)
        if accepted:
            log.info("webhook_sent", status_code=outcome["status_code"], attempt=len(attempts))
            return attempts, True, False
        log.warning("webhook_failed", status_code=outcome["status_code"], error=outcome["error"], attempt=len(attempts))
        if not retryable or len(attempts) >= max_attempts:
            return attempts, False, retryable
        await asyncio.sleep(min(2 ** len(attempts), _MAX_BACKOFF_S))


async def _deliver(delivery: dict, max_attempts: int) -> bool | None:
    """Send a logged delivery, then leave it to the worker for later if it may still succeed.

    @return bool - whether the receiver accepted it, or None if it is already being sent
    """
    if not await webhook_log.start(delivery, max_attempts * (settings.webhook_timeout + _MAX_BACKOFF_S)):
        return None
    attempts, accepted, retryable = await _send(delivery["url"], delivery["payload"], delivery["owner"], delivery["id"], max_attempts)
    delivery["attempts"] += attempts
    if accepted:
        await webhook_log.finish(delivery, webhook_log.DELIVERED)
    elif retryable and delivery["retry_round"] < len(_LATER_RETRIES_S):
        delay = _LATER_RETRIES_S[delivery["retry_round"]]
        delivery["retry_round"] += 1
        await webhook_log.finish(delivery, webhook_log.RETRYING, retry_in=delay)
    else:
        await webhook_log.finish(delivery, webhook_log.FAILED)
    return accepted


async def send_webhook(
    webhook_url: str,
    *,
    job_id: str,
    job_type: str,
    status: str,
    pages_scraped: int = 0,
    total_pages: int | None = None,
    error: str | None = None,
    event: str | None = None,
    data: dict | None = None,
    owner: str | None = None,
) -> bool:
    """POST a job's outcome or progress to its webhook, signed if a secret is set, with retries. Only outcomes are logged.

    @param owner str - API key that created the job; defaults to the one this code runs for
    @return bool - whether the receiver accepted it
    """
    payload = _payload(job_id=job_id, job_type=job_type, status=status, pages_scraped=pages_scraped, total_pages=total_pages, error=error)
    if event:
        payload.update(event=event, data=data)
    if event in _PROGRESS_EVENTS:
        return await post_webhook(webhook_url, payload, owner=owner)
    delivery = webhook_log.new(webhook_url, payload, access.owner_id() if owner is None else owner)
    return bool(await _deliver(delivery, settings.webhook_retries + 1))


async def post_webhook(webhook_url: str, payload: dict, *, owner: str | None = None, delivery_id: str | None = None) -> bool:
    """POST a payload with quick retries only, without logging it.

    @return bool - whether the receiver accepted it
    """
    _, accepted, _ = await _send(webhook_url, payload, access.owner_id() if owner is None else owner, delivery_id or uuid.uuid4().hex[:16], settings.webhook_retries + 1)
    return accepted


async def redeliver(delivery: dict) -> bool:
    """Send a logged delivery again under the same id; if it fails, the later retries start over.

    @return bool - False if it is already being sent
    """
    delivery["retry_round"] = 0
    return await _deliver(delivery, 1) is not None


async def retry_delivery(delivery: dict) -> bool | None:
    """Make the next scheduled attempt of a delivery."""
    return await _deliver(delivery, 1)


async def send_test(webhook_url: str) -> dict:
    """Send a sample payload once, without logging it.

    @return dict - the attempt
    """
    await assert_public_url(webhook_url, target=False)
    return await _attempt(webhook_url, _payload(job_id="0" * 12, job_type="test", status="completed"), access.owner_id(), "test")
