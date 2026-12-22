from __future__ import annotations

import asyncio
import time

from pawgrab.engine.browser import BrowserPool
from pawgrab.engine.proxy_pool import ProxyPool

_browser_pool: BrowserPool | None = None
_pool_lock = asyncio.Lock()
_pool_retry_at = 0.0
_POOL_RETRY_S = 30.0

_proxy_pool: ProxyPool | None = None
_proxy_lock = asyncio.Lock()


async def get_browser_pool() -> BrowserPool:
    global _browser_pool, _pool_retry_at
    if _browser_pool is None:
        async with _pool_lock:
            if _browser_pool is None:
                if time.monotonic() < _pool_retry_at:
                    raise RuntimeError("Browser pool failed to start recently")
                pool = BrowserPool()
                try:
                    await pool.start()
                except Exception:
                    _pool_retry_at = time.monotonic() + _POOL_RETRY_S
                    raise
                _browser_pool = pool
    return _browser_pool


async def close_browser_session(session_id: str) -> None:
    """Drop a session's browser profile, if a pool is running and has one."""
    if _browser_pool is not None:
        await _browser_pool.close_session(session_id)


async def shutdown_browser_pool():
    global _browser_pool
    if _browser_pool is not None:
        await _browser_pool.stop()
        _browser_pool = None


async def get_proxy_pool() -> ProxyPool:
    global _proxy_pool
    if _proxy_pool is None:
        async with _proxy_lock:
            if _proxy_pool is None:
                pool = ProxyPool()
                await pool.start()
                _proxy_pool = pool
    return _proxy_pool


async def shutdown_proxy_pool():
    global _proxy_pool
    if _proxy_pool is not None:
        await _proxy_pool.stop()
        _proxy_pool = None


async def try_browser_pool() -> BrowserPool | None:
    try:
        return await get_browser_pool()
    except Exception:
        return None


async def try_proxy_pool() -> ProxyPool | None:
    try:
        return await get_proxy_pool()
    except Exception:
        return None
