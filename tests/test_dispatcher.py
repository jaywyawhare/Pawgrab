import asyncio

import pytest

from pawgrab.engine import dispatcher as dispatcher_module
from pawgrab.engine.dispatcher import MemoryAdaptiveDispatcher, _get_memory_percent


class TestMemoryAdaptiveDispatcher:
    def test_initial_concurrency(self):
        d = MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=5)
        assert d.current_concurrency == 5

    async def test_acquire_release(self):
        d = MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=2)
        await d.acquire()
        d.release()

    def test_get_stats(self):
        d = MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=5, memory_threshold=80.0)
        stats = d.get_stats()
        assert stats["min_concurrency"] == 1
        assert stats["max_concurrency"] == 5
        assert stats["memory_threshold_percent"] == 80.0
        assert "memory_usage_percent" in stats

    async def test_busy_dispatcher_still_scales_down(self):
        """Every slot taken is exactly when memory runs out, and lowering the limit then used to do nothing."""
        d = MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=3)
        for _ in range(3):
            await d.acquire()
        await d._adjust_semaphore(1)
        assert d.current_concurrency == 1
        for _ in range(3):
            d.release()
        await d.acquire()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(d.acquire(), 0.01)
        await d._adjust_semaphore(2)
        await asyncio.wait_for(d.acquire(), 0.01)

    async def test_slot_is_released_after_an_error(self):
        d = MemoryAdaptiveDispatcher(min_concurrency=1, max_concurrency=1)
        with pytest.raises(ValueError):
            async with d.slot():
                raise ValueError
        await asyncio.wait_for(d.acquire(), 0.01)

    async def test_start_stop(self):
        d = MemoryAdaptiveDispatcher(
            min_concurrency=1,
            max_concurrency=3,
            check_interval=0.1,
        )
        await d.start()
        assert d.current_concurrency == 3
        await d.stop()


class TestGetMemoryPercent:
    def test_returns_float(self):
        result = _get_memory_percent()
        assert isinstance(result, float)
        assert 0.0 <= result <= 100.0

    def test_container_limit_counts(self, tmp_path, monkeypatch):
        """/proc/meminfo describes the host, which may be idle while the container is about to be killed."""
        (tmp_path / "memory.max").write_text("1000\n")
        (tmp_path / "memory.current").write_text("990\n")
        (tmp_path / "memory.stat").write_text("anon 900\ninactive_file 40\n")
        monkeypatch.setattr(dispatcher_module, "_CGROUP", tmp_path)
        assert _get_memory_percent() == 95.0
        (tmp_path / "memory.max").write_text("max\n")
        assert dispatcher_module._cgroup_percent() == 0.0
