from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import structlog

from pawgrab.config import settings

logger = structlog.get_logger()
_mem_fallback_warned = False
_CGROUP = Path("/sys/fs/cgroup")


def _cgroup_percent() -> float:
    """Memory use as a percentage of the cgroup v2 limit, or 0.0 without one."""
    try:
        limit = int((_CGROUP / "memory.max").read_text())
        stat = dict(line.split() for line in (_CGROUP / "memory.stat").read_text().splitlines())
        used = int((_CGROUP / "memory.current").read_text()) - int(stat.get("inactive_file", 0))
        return used / limit * 100
    except (OSError, ValueError, ZeroDivisionError):
        return 0.0


def _get_memory_percent() -> float:
    """Memory use as a percentage of the system or the container, whichever is fuller."""
    return max(_cgroup_percent(), _system_percent())


def _system_percent() -> float:
    """Memory use as a percentage of the system, or 0.0 if it cannot be read."""
    global _mem_fallback_warned
    try:
        with open("/proc/meminfo") as f:
            mem_info = {parts[0].rstrip(":"): int(parts[1]) for parts in map(str.split, f) if len(parts) >= 2}
        total = mem_info.get("MemTotal", 1)
        available = mem_info.get("MemAvailable", total)
        return ((total - available) / total) * 100
    except FileNotFoundError:
        pass
    try:
        import psutil

        return psutil.virtual_memory().percent
    except ImportError:
        pass
    if not _mem_fallback_warned:
        _mem_fallback_warned = True
        logger.warning(
            "memory_monitoring_unavailable",
            hint="Install psutil for memory-adaptive concurrency on non-Linux systems",
        )
    return 0.0


class MemoryAdaptiveDispatcher:
    def __init__(
        self,
        min_concurrency: int | None = None,
        max_concurrency: int | None = None,
        memory_threshold: float | None = None,
        check_interval: float = 5.0,
    ):
        self._max = max_concurrency or settings.max_concurrency
        self._min = min(min_concurrency or settings.min_concurrency, self._max)
        self._threshold = memory_threshold or settings.memory_threshold_percent
        self._check_interval = check_interval
        self._current_concurrency = self._max
        self._semaphore = asyncio.Semaphore(self._max)
        self._to_withhold = 0
        self._monitor_task: asyncio.Task | None = None
        self._running = False

    @property
    def current_concurrency(self) -> int:
        return self._current_concurrency

    async def start(self) -> None:
        """Start the memory monitoring loop."""
        if self._running:
            return
        self._running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info(
            "dispatcher_started",
            min_concurrency=self._min,
            max_concurrency=self._max,
            memory_threshold=self._threshold,
        )

    async def stop(self) -> None:
        """Stop the memory monitoring loop."""
        self._running = False
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
        logger.info("dispatcher_stopped")

    async def acquire(self) -> None:
        """Acquire a concurrency slot (blocks if at capacity)."""
        await self._semaphore.acquire()

    def release(self) -> None:
        """Release a concurrency slot."""
        if self._to_withhold:
            self._to_withhold -= 1
        else:
            self._semaphore.release()

    @asynccontextmanager
    async def slot(self):
        """Hold a concurrency slot for the length of a block."""
        await self.acquire()
        try:
            yield
        finally:
            self.release()

    async def _adjust_semaphore(self, new_level: int) -> None:
        """Change the number of slots, keeping current holders and waiters."""
        for _ in range(new_level - self._current_concurrency):
            self.release()
        for _ in range(self._current_concurrency - new_level):
            if self._semaphore.locked():
                self._to_withhold += 1
            else:
                await self._semaphore.acquire()
        self._current_concurrency = new_level

    async def _monitor_loop(self) -> None:
        """Periodically check memory and adjust concurrency."""
        while self._running:
            try:
                mem_pct = _get_memory_percent()
                if mem_pct > self._threshold:
                    new_level = max(self._min, self._current_concurrency - 1)
                    if new_level < self._current_concurrency:
                        await self._adjust_semaphore(new_level)
                        logger.warning(
                            "dispatcher_scaling_down",
                            memory_percent=round(mem_pct, 1),
                            concurrency=new_level,
                        )
                elif mem_pct < self._threshold - 10:
                    new_level = min(self._max, self._current_concurrency + 1)
                    if new_level > self._current_concurrency:
                        await self._adjust_semaphore(new_level)
                        logger.info(
                            "dispatcher_scaling_up",
                            memory_percent=round(mem_pct, 1),
                            concurrency=new_level,
                        )
            except Exception as exc:
                logger.debug("dispatcher_monitor_error", error=str(exc))
            await asyncio.sleep(self._check_interval)

    def get_stats(self) -> dict:
        """Return current dispatcher statistics."""
        return {
            "current_concurrency": self._current_concurrency,
            "min_concurrency": self._min,
            "max_concurrency": self._max,
            "memory_threshold_percent": self._threshold,
            "memory_usage_percent": round(_get_memory_percent(), 1),
        }
