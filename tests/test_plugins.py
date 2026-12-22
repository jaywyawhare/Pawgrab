import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.config import settings
from pawgrab.engine import plugins as plugins_module
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.hooks import HookManager
from pawgrab.engine.plugins import PluginManager, load_plugins_from_config
from pawgrab.engine.scrape_service import scrape_url

_PAGE = "<html><head><title>T</title></head><body><article><p>" + "ordinary words to read here " * 60 + "SECRET</p></article></body></html>"


@pytest.fixture
def manager(monkeypatch):
    manager = PluginManager()
    monkeypatch.setattr(plugins_module, "plugin_manager", manager)
    return manager


@pytest.fixture
def module(monkeypatch):
    def add(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)

    return add


async def _scrape(**kwargs):
    with (
        patch("pawgrab.engine.scrape_service.guard_url", AsyncMock()),
        patch("pawgrab.engine.scrape_service.fetch_page", AsyncMock(return_value=FetchResult(_PAGE, 200, "https://a.com/", readability_html=_PAGE))) as fetch,
    ):
        return await scrape_url("https://a.com/", **kwargs), fetch


class Redact:
    def after_fetch(self, *, result, **_):
        result.html = result.html.replace("SECRET", "XXX")


async def test_sync_and_async_handlers_run_in_order(manager):
    seen = []

    class First:
        def before_fetch(self, *, url):
            seen.append(("first", url))

    class Second:
        async def before_fetch(self, *, url):
            seen.append(("second", url))

    manager.register_plugin("a", First())
    manager.register_plugin("b", Second())
    assert await manager.fire("before_fetch", url="u") is True
    assert seen == [("first", "u"), ("second", "u")]


async def test_failing_plugin_is_isolated_and_reported(manager):
    seen = []

    class Bad:
        def before_fetch(self, **_):
            raise RuntimeError("boom")

    class Good:
        def before_fetch(self, **_):
            seen.append(1)

    manager.register_plugin("bad", Bad())
    manager.register_plugin("good", Good())
    assert await manager.fire("before_fetch", url="u") is False
    assert seen == [1]


def test_load_plugins_from_config(manager, module, monkeypatch):
    module("fake_ok", Plugin=type("Plugin", (), {"name": "ok"}))
    module("fake_empty")
    monkeypatch.setattr(settings, "plugins", "fake_empty, missing.module ,fake_ok,")
    load_plugins_from_config()
    load_plugins_from_config()
    assert manager.names == ["ok"]


async def test_plugin_changes_the_scrape_result(manager):
    manager.register_plugin("redact", Redact())
    response, _ = await _scrape()
    assert "SECRET" not in response.markdown and "XXX" in response.markdown


async def test_plugin_runs_before_the_hook_of_the_call(manager):
    """A per-call hook must not see, and hand out, what a plugin removes."""
    seen = []

    async def capture(*, result, **_):
        seen.append(result.html)

    hooks = HookManager()
    hooks.register("after_fetch", capture)
    manager.register_plugin("redact", Redact())
    await _scrape(hooks=hooks)
    assert len(seen) == 1 and "SECRET" not in seen[0]


async def test_plugin_sees_the_error_of_a_failed_scrape(manager):
    seen = []

    class Watch:
        def on_error(self, *, url, error):
            seen.append((url, type(error)))

    manager.register_plugin("watch", Watch())
    with patch("pawgrab.engine.scrape_service.guard_url", AsyncMock(side_effect=PermissionError("no"))), pytest.raises(PermissionError):
        await scrape_url("https://a.com/")
    assert seen == [("https://a.com/", PermissionError)]


async def test_cached_result_belongs_to_the_plugins_that_made_it(manager, fake_redis):
    _, fetch = await _scrape(cache_ttl=60)
    assert fetch.await_count == 1
    manager.register_plugin("redact", Redact())
    response, fetch = await _scrape(cache_ttl=60)
    assert fetch.await_count == 1 and "SECRET" not in response.markdown
    response, fetch = await _scrape(cache_ttl=60)
    assert fetch.await_count == 0 and response.cache_hit and "SECRET" not in response.markdown


async def test_uncacheable_plugin_runs_on_every_scrape(manager, fake_redis):
    manager.register_plugin("live", type("Live", (), {"cacheable": False})())
    for _ in range(2):
        _, fetch = await _scrape(cache_ttl=60)
        assert fetch.await_count == 1


async def test_result_of_a_failed_plugin_is_not_shared(manager, fake_redis):
    class Bad:
        def after_fetch(self, **_):
            raise RuntimeError("boom")

    manager.register_plugin("bad", Bad())
    with patch("pawgrab.engine.index.upsert", AsyncMock()) as upsert:
        response, _ = await _scrape(cache_ttl=60)
    assert response.success
    assert not any(":cache:" in key for key in fake_redis.data)
    upsert.assert_not_awaited()
