import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from pawgrab.config import settings
from pawgrab.engine import live_session, profiles
from pawgrab.main import app
from tests.test_interact import FakePage, FakePool

pytestmark = pytest.mark.usefixtures("live_sessions")
STATE = {"cookies": [{"name": "sid", "value": "S3CRET", "domain": "example.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}], "origins": []}


class StatefulPool(FakePool):
    def __init__(self):
        super().__init__()
        self.states = []

    async def new_isolated_page(self, storage_state=None):
        self.states.append(storage_state)
        page = FakePage("about:blank")
        page.context = self
        return page

    async def storage_state(self):
        return STATE


@pytest.fixture
def pool(monkeypatch, fake_redis):
    pool = StatefulPool()
    for module in ("browser_sessions", "interact"):
        monkeypatch.setattr(f"pawgrab.api.{module}.try_browser_pool", AsyncMock(return_value=pool))
    return pool


async def test_session_from_blank_to_deleted(client, pool):
    created = await client.post("/browser/sessions", json={})
    assert created.status_code == 200, created.text
    session = created.json()
    assert session["current_url"] == "about:blank"
    path = f"/browser/sessions/{session['id']}"
    page = (await client.post(f"{path}/interact", json={"url": "https://example.com/a", "actions": [{"type": "wait", "amount": 1}]})).json()
    assert page["current_url"] == "https://example.com/a" and "Hello" in page["markdown"]
    listed = (await client.get("/browser/sessions")).json()
    assert [s["id"] for s in listed["sessions"]] == [session["id"]] and listed["limit"] == settings.live_session_max
    assert (await client.get(page["screenshot_url"])).content.startswith(b"\x89PNG")
    assert (await client.delete(path)).json() == {"success": True, "id": session["id"], "profile_saved": False}
    assert len(pool.released) == 1
    for response in (await client.get(path), await client.delete(path), await client.post(f"{path}/interact", json={}), await client.get(f"{path}/screenshot")):
        assert response.status_code == 404


async def test_private_targets_are_refused_and_do_not_use_a_slot(client, pool, monkeypatch):
    monkeypatch.setattr(settings, "live_session_max", 1)
    assert (await client.post("/browser/sessions", json={"url": "http://127.0.0.1/"})).status_code == 400
    session = (await client.post("/browser/sessions", json={})).json()
    refused = await client.post(f"/browser/sessions/{session['id']}/interact", json={"url": "http://169.254.169.254/"})
    assert refused.status_code == 400
    assert (await client.post("/browser/sessions", json={})).status_code == 503


async def test_session_led_to_a_private_address_ends_with_a_400(client, pool, monkeypatch):
    session = (await client.post("/browser/sessions", json={"url": "https://example.com/"})).json()

    async def _redirected(page, url, **kw):
        page.url = "http://127.0.0.1/admin"

    monkeypatch.setattr(live_session, "goto_public", _redirected)
    path = f"/browser/sessions/{session['id']}"
    assert (await client.post(f"{path}/interact", json={"url": "https://example.com/go"})).status_code == 400
    assert (await client.get(path)).status_code == 404
    assert len(pool.released) == 1


async def test_lifetime_ends_a_session_that_is_kept_busy(pool, monkeypatch):
    monkeypatch.setattr(settings, "live_session_max_lifetime", 600)
    sid, _ = await live_session.start(pool, None, 1000, [], ttl=5000, idle_ttl=20)
    info = live_session.describe(sid)
    assert info["expires_at"] - info["created_at"] == 600 and info["idle_ttl"] == 20
    live_session._LIVE[sid]["busy"] = 1
    live_session._LIVE[sid]["last_used"] -= 100
    assert live_session.exists(sid)
    live_session._LIVE[sid]["expires"] = time.time() - 1
    assert not live_session.exists(sid)
    await asyncio.sleep(0.01)
    assert len(pool.released) == 1


async def test_profile_is_loaded_and_saved_by_one_session_at_a_time(client, pool):
    body = {"profile": "shop", "save_profile": True}
    first = (await client.post("/browser/sessions", json=body)).json()
    assert (await client.post("/browser/sessions", json=body)).status_code == 409
    assert (await client.delete(f"/browser/sessions/{first['id']}")).json()["profile_saved"] is True
    assert (await profiles.load("shop"))["cookies"] == STATE["cookies"]
    readers = [await client.post("/browser/sessions", json={"profile": "shop"}) for _ in range(2)]
    assert [r.status_code for r in readers] == [200, 200]
    assert pool.states == [None, STATE, STATE]
    assert (await profiles.info("shop"))["in_use"] is False


async def test_failed_start_frees_the_profile(client, pool, monkeypatch):
    monkeypatch.setattr(live_session, "goto_public", AsyncMock(side_effect=TimeoutError))
    response = await client.post("/browser/sessions", json={"url": "https://example.com/", "profile": "shop", "save_profile": True})
    assert response.status_code >= 500
    assert len(pool.released) == 1
    await profiles.unlock("shop", await profiles.lock("shop"))


async def test_unknown_profile_is_a_404_and_saving_needs_a_name(client, pool):
    assert (await client.post("/browser/sessions", json={"profile": "nope"})).status_code == 404
    assert (await client.post("/browser/sessions", json={"save_profile": True})).status_code == 422
    assert not pool.states


async def test_profile_without_redis_is_a_503(client, monkeypatch):
    monkeypatch.setattr("pawgrab.api.browser_sessions.try_browser_pool", AsyncMock(return_value=StatefulPool()))
    response = await client.post("/browser/sessions", json={"profile": "shop"})
    assert response.status_code == 503 and response.json()["code"] == "queue_unavailable"


async def _disconnected_post(path, body, after):
    """POST through the whole middleware stack, going away *after* seconds.
    @return tuple - (status, seconds taken)
    """
    sent, inbox = [], asyncio.Queue()
    inbox.put_nowait({"type": "http.request", "body": body, "more_body": False})
    asyncio.get_running_loop().call_later(after, inbox.put_nowait, {"type": "http.disconnect"})

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        "client": ("1.2.3.4", 5),
        "server": ("test", 80),
    }
    started = time.monotonic()
    await asyncio.wait_for(app(scope, inbox.get, _send), 20)
    return (sent[0]["status"] if sent else None), time.monotonic() - started


async def test_client_that_goes_away_leaves_no_page_open(pool, monkeypatch):
    async def _hang(*args, **kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(live_session, "goto_public", _hang)
    _, seconds = await _disconnected_post("/browser/sessions", b'{"url": "https://example.com/"}', 0.2)
    assert seconds < 5
    assert len(pool.states) == len(pool.released) == 1
    assert not live_session._LIVE and live_session._opening == 0


async def test_client_that_goes_away_stops_the_actions_but_keeps_the_session(pool, monkeypatch):
    sid, _ = await live_session.start(pool, None, 1000, [])
    body = b'{"actions": [{"type": "wait", "amount": 20000}]}'
    _, seconds = await _disconnected_post(f"/browser/sessions/{sid}/interact", body, 0.2)
    assert seconds < 5
    assert live_session.describe(sid)["busy"] is False


async def test_actions_on_a_frozen_page_end_at_the_timeout(client, pool, monkeypatch):
    monkeypatch.setattr(live_session, "_ACTION_GRACE_S", 0.1)
    session = (await client.post("/browser/sessions", json={"url": "https://example.com/"})).json()
    live_session._LIVE[session["id"]]["page"].evaluate = lambda script: asyncio.sleep(30)
    started = time.monotonic()
    body = {"timeout": 1000, "actions": [{"type": "scroll", "direction": "down"}]}
    response = await client.post(f"/browser/sessions/{session['id']}/interact", json=body)
    assert response.status_code == 502 and time.monotonic() - started < 5
    assert (await client.delete(f"/browser/sessions/{session['id']}")).status_code == 200
