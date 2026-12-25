from __future__ import annotations

import asyncio
from collections.abc import Coroutine

import structlog
from fastapi import Request

from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.auth import log_path

logger = structlog.get_logger()

_UNWIND_S = 10.0


async def _gone(request: Request) -> None:
    """Wait for the client to go away; request.is_disconnected() never notices it behind the middleware stack."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def while_connected(request: Request, work: Coroutine):
    """Await *work*, cancelling it when the client goes away."""
    task = asyncio.ensure_future(work)
    gone = asyncio.create_task(_gone(request))
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if task.done() or gone.exception():
            return await task
        logger.info("client_disconnected", path=log_path(request))
        raise PawgrabError(499, ErrorCode.INTERNAL_ERROR, "The client disconnected")
    finally:
        gone.cancel()
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=_UNWIND_S)
