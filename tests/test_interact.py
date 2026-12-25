import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.config import settings
from pawgrab.engine import live_session
from pawgrab.models.scrape import ActionType, PageAction
from pawgrab.utils.url_safety import SSRFError

pytestmark = pytest.mark.usefixtures("live_sessions")


class FakePage:
    def __init__(self, url="https://example.com"):
        self.url = url
        self._html = "<html><head><title>Hi</title></head><body><article><h1>Hello</h1><p>World content here.</p></article></body></html>"
        self.goto_calls = []

    def on(self, event, handler):
        pass

    remove_listener = on

    async def goto(self, url, **kw):
        self.goto_calls.append(url)
        self.url = url

    async def content(self):
        return self._html

    async def screenshot(self, **kw):
        return b"\x89PNG\r\n\x1a\nFAKE"


class FakePool:
    def __init__(self):
        self.released = []
        self.page = FakePage()

    async def new_isolated_page(self):
        return self.page

    async def release_isolated_page(self, page):
        self.released.append(page)


async def test_start_keeps_page_alive_and_renders():
    pool = FakePool()
    scrape_id, rendered = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    assert scrape_id in live_session._LIVE
    assert "Hello" in rendered["markdown"]
    assert pool.released == []


async def test_interact_code_runs_actions_and_rerenders():
    pool = FakePool()
    scrape_id, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    out = await live_session.interact_code(scrape_id, [PageAction(type=ActionType.WAIT, amount=1)], 30_000, ["markdown"])
    assert "markdown" in out
    assert out["action_warnings"] == []


async def test_interact_missing_session_raises():
    with pytest.raises(KeyError):
        await live_session.interact_code("nope", [], 30_000, ["markdown"])


async def test_screenshot_and_close():
    pool = FakePool()
    scrape_id, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    png = await live_session.screenshot(scrape_id)
    assert png.startswith(b"\x89PNG")
    assert await live_session.close(scrape_id) is True
    assert pool.page in pool.released
    assert await live_session.close(scrape_id) is False


async def test_ttl_reaps_idle_session(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(live_session.settings, "live_session_ttl", 0)
    scrape_id, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    assert live_session.exists(scrape_id) is False


async def test_interact_ai_plans_actions():
    pool = FakePool()
    scrape_id, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])

    class P:
        async def extract(self, content, prompt, schema_hint=None, json_schema=None):
            return {"actions": [{"type": "wait", "amount": 1}]}

    with patch("pawgrab.ai.extractor.get_provider", return_value=P()):
        out = await live_session.interact_ai(scrape_id, "wait a moment", 30_000, ["markdown"])
    assert out["planned_actions"][0]["type"] == "wait"


async def test_start_live_endpoint(client):
    pool = FakePool()
    with patch("pawgrab.api.interact.try_browser_pool", new_callable=AsyncMock, return_value=pool):
        resp = await client.post("/scrape/live", json={"url": "https://example.com", "formats": ["markdown"]})
    data = resp.json()
    assert resp.status_code == 200
    assert data["scrape_id"]
    assert data["live_view_url"].endswith("/live.png")


async def test_start_live_endpoint_503_without_pool(client):
    with patch("pawgrab.api.interact.try_browser_pool", new_callable=AsyncMock, return_value=None):
        resp = await client.post("/scrape/live", json={"url": "https://example.com"})
    assert resp.status_code == 503


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://127.0.0.1:6379/", "http://169.254.169.254/latest/meta-data/", "javascript:alert(1)"])
async def test_start_live_refuses_local_targets(client, url):
    pool = FakePool()
    with patch("pawgrab.api.interact.try_browser_pool", new_callable=AsyncMock, return_value=pool):
        resp = await client.post("/scrape/live", json={"url": url})
    assert resp.status_code in (400, 422)
    assert pool.page.goto_calls == []


async def test_start_live_refuses_file_urls_even_when_private_urls_are_allowed(client, monkeypatch):
    monkeypatch.setattr(settings, "allow_private_urls", True)
    pool = FakePool()
    with patch("pawgrab.api.interact.try_browser_pool", new_callable=AsyncMock, return_value=pool):
        assert (await client.post("/scrape/live", json={"url": "file:///etc/passwd"})).status_code == 422
    assert pool.page.goto_calls == []


async def test_interact_ai_without_a_provider_is_a_503(client):
    scrape_id, _ = await live_session.start(FakePool(), "https://example.com", 30_000, ["markdown"])
    with patch("pawgrab.ai.extractor.get_provider", side_effect=RuntimeError("no key")):
        resp = await client.post(f"/scrape/{scrape_id}/interact", json={"mode": "ai", "prompt": "x"})
    assert (resp.status_code, resp.json()["code"]) == (503, "llm_unavailable")


async def test_dead_live_page_is_a_502(client):
    pool = FakePool()
    scrape_id, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    pool.page.screenshot = AsyncMock(side_effect=OSError("Target closed"))
    pool.page.content = AsyncMock(side_effect=OSError("Target closed"))
    assert (await client.get(f"/scrape/{scrape_id}/live.png")).status_code == 502
    assert (await client.post(f"/scrape/{scrape_id}/interact", json={})).status_code == 502


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://169.254.169.254/latest/meta-data/", "http://localhost:6379/"])
async def test_start_refuses_internal_targets(url):
    pool = FakePool()
    with pytest.raises(SSRFError):
        await live_session.start(pool, url, 30_000, ["markdown"])
    assert pool.page.goto_calls == []


async def test_start_refuses_redirect_to_internal_address():
    pool = FakePool()

    async def goto(url, **kw):
        pool.page.url = "http://10.0.0.5/admin"

    pool.page.goto = goto
    with pytest.raises(SSRFError):
        await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    assert pool.released == [pool.page]
    assert not live_session._LIVE


async def test_session_that_navigates_inward_is_closed():
    pool = FakePool()
    sid, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    pool.page.url = "http://10.0.0.5/admin"
    with pytest.raises(SSRFError):
        await live_session.interact_code(sid, [], 30_000, ["html"])
    assert sid not in live_session._LIVE
    assert pool.released == [pool.page]


async def test_failed_render_releases_page():
    pool = FakePool()
    pool.page.content = AsyncMock(side_effect=RuntimeError("page crashed"))
    with pytest.raises(RuntimeError):
        await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    assert pool.released == [pool.page]
    assert not live_session._LIVE


async def test_cancelled_start_releases_page():
    pool = FakePool()

    async def goto(url, **kw):
        await asyncio.sleep(60)

    pool.page.goto = goto
    task = asyncio.create_task(live_session.start(pool, "https://example.com", 30_000, ["markdown"]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.released == [pool.page]


async def test_capacity_holds_for_concurrent_starts(monkeypatch):
    monkeypatch.setattr(live_session.settings, "live_session_max", 1)
    pool = FakePool()

    async def goto(url, **kw):
        await asyncio.sleep(0.02)

    pool.page.goto = goto
    results = await asyncio.gather(*(live_session.start(pool, "https://example.com", 30_000, ["markdown"]) for _ in range(4)), return_exceptions=True)
    assert sum(isinstance(r, RuntimeError) for r in results) == 3
    assert len(live_session._LIVE) == 1


async def test_idle_session_closed_without_further_requests(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(live_session.settings, "live_session_ttl", 0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(live_session.asyncio, "sleep", lambda s: real_sleep(0.01))
    await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    await real_sleep(0.1)
    assert pool.released == [pool.page]


async def test_interactions_run_one_at_a_time_and_are_not_reaped(monkeypatch):
    pool = FakePool()
    sid, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    active = peak = 0

    async def run_actions(page, actions, timeout):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        monkeypatch.setattr(live_session.settings, "live_session_ttl", -1)
        assert live_session.exists(sid)
        await asyncio.sleep(0.02)
        active -= 1
        return []

    with patch.object(live_session, "run_actions", run_actions):
        await asyncio.gather(*(live_session.interact_code(sid, [], 30_000, ["markdown"]) for _ in range(3)))
    assert peak == 1


async def test_interact_ai_sees_body_and_drops_js_actions():
    pool = FakePool()
    pool.page._html = f"<html><head><style>{'x' * 50_000}</style></head><body><button id='accept'>Accept</button></body></html>"
    sid, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    seen = {}

    class P:
        async def extract(self, content, prompt, schema_hint=None, json_schema=None):
            seen["content"] = content
            return {"actions": [{"type": "execute_js", "text": "fetch('//evil')"}, "junk", {"type": "wait", "amount": 1}]}

    with patch("pawgrab.ai.extractor.get_provider", return_value=P()):
        out = await live_session.interact_ai(sid, "accept cookies", 30_000, ["markdown"])
    assert "accept" in seen["content"]
    assert [a["type"] for a in out["planned_actions"]] == ["wait"]


async def test_unresponsive_page_does_not_hold_the_session(monkeypatch):
    pool = FakePool()
    sid, _ = await live_session.start(pool, "https://example.com", 30_000, ["markdown"])
    monkeypatch.setattr(live_session, "_RENDER_TIMEOUT_S", 0.01)
    pool.page.content = lambda: asyncio.sleep(60)
    with pytest.raises(TimeoutError):
        await live_session.interact_code(sid, [], 30_000, ["markdown"])
    assert live_session._LIVE[sid]["busy"] == 0


async def test_live_view_of_a_private_address_is_refused(client):
    scrape_id, _ = await live_session.start(FakePool(), "https://example.com", 30_000, ["markdown"])
    with patch("pawgrab.engine.live_session.screenshot", new_callable=AsyncMock, side_effect=SSRFError("private")):
        assert (await client.get(f"/scrape/{scrape_id}/live.png")).status_code == 400


async def test_start_live_refuses_a_page_that_redirects_to_a_private_address(client):
    with patch("pawgrab.api.interact.try_browser_pool", new_callable=AsyncMock, return_value=FakePool()):
        with patch("pawgrab.engine.live_session.start", new_callable=AsyncMock, side_effect=SSRFError("private")):
            assert (await client.post("/scrape/live", json={"url": "https://example.com"})).status_code == 400
