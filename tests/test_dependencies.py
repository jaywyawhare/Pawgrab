import pytest

from pawgrab import dependencies
from pawgrab.engine.browser import BrowserPool


@pytest.fixture(autouse=True)
def _no_pool(monkeypatch):
    monkeypatch.setattr(dependencies, "_browser_pool", None)
    monkeypatch.setattr(dependencies, "_pool_retry_at", 0.0)


async def test_failed_browser_start_is_retried_later(monkeypatch):
    """The unusable pool used to be kept, so every later render failed until a restart."""
    starts = []

    async def start(self):
        starts.append(self)
        if len(starts) == 1:
            raise RuntimeError("no browser")

    monkeypatch.setattr(BrowserPool, "start", start)
    assert await dependencies.try_browser_pool() is None
    assert await dependencies.try_browser_pool() is None
    assert len(starts) == 1
    monkeypatch.setattr(dependencies, "_pool_retry_at", 0.0)
    assert await dependencies.try_browser_pool() is starts[1]
