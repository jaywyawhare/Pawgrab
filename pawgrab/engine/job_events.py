from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import orjson
import structlog

from pawgrab.models.common import WebhookEvent

logger = structlog.get_logger()
_QUEUE_SIZE = 20
_QUEUE_WAIT_S = 5.0
_FLUSH_S = 10.0
_MAX_FAILURES = 3
_MAX_DATA_BYTES = 1_000_000
_FINAL = frozenset({WebhookEvent.COMPLETED, WebhookEvent.FAILED, WebhookEvent.CANCELLED})


def _page_data(result: dict) -> dict:
    """A page result for a webhook, cut down to its outline when it is too large."""
    if len(orjson.dumps(result)) <= _MAX_DATA_BYTES:
        return result
    return {**{key: result.get(key) for key in ("success", "url", "error", "metadata")}, "content_omitted": True}


class JobNotifier:
    def __init__(self, url: str | None, events: list[str] | None, *, job_id: str, job_type: str, send: Callable[..., Awaitable[bool]]):
        self._url = url
        self._events = events
        self._send = send
        self._job = {"job_id": job_id, "job_type": job_type}
        self._queue: asyncio.Queue[dict] = asyncio.Queue(_QUEUE_SIZE)
        self._task: asyncio.Task | None = None
        self._failures = 0

    async def started(self) -> None:
        await self._enqueue(WebhookEvent.STARTED, status="in_progress")

    async def page(self, result: dict, done: int, total: int | None = None) -> None:
        """Announce a processed page, giving up on the receiver after repeated failures."""
        if self._events and WebhookEvent.PAGE in self._events:
            await self._enqueue(WebhookEvent.PAGE, status="in_progress", pages_scraped=done, total_pages=total, data=_page_data(result))

    async def _enqueue(self, event: str, **payload) -> None:
        if not self._url or not self._events or event not in self._events or self._failures >= _MAX_FAILURES:
            return
        if self._task is None:
            self._task = asyncio.create_task(self._deliver())
        try:
            await asyncio.wait_for(self._queue.put({"event": event, **payload}), _QUEUE_WAIT_S)
        except TimeoutError:
            logger.warning("webhook_event_dropped", event_type=event, **self._job)

    async def _deliver(self) -> None:
        while True:
            payload = await self._queue.get()
            try:
                if self._failures < _MAX_FAILURES:
                    self._failures = 0 if await self._send(self._url, **self._job, **payload) else self._failures + 1
            finally:
                self._queue.task_done()

    async def flush(self) -> None:
        """Give queued events a moment to go out, then stop delivering."""
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), _FLUSH_S)
        except TimeoutError:
            logger.warning("webhook_events_unsent", unsent=self._queue.qsize(), **self._job)
        finally:
            self.stop()

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def finish(self, status: str, **payload) -> None:
        """Send the event that ends the job, after those still queued."""
        await self.flush()
        if not self._url or (self._events is None and status not in _FINAL) or (self._events is not None and status not in self._events):
            return
        event = {"event": status} if self._events is not None else {}
        await self._send(self._url, **self._job, status=status, **payload, **event)
