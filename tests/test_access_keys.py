import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import HttpUrl

from pawgrab.config import settings
from pawgrab.engine import access, api_keys, index, live_session, monitors, profiles, scheduler, sessions, webhook, webhook_log
from pawgrab.engine.access import ApiKey, normalize_domain
from pawgrab.engine.actions import run_actions
from pawgrab.engine.browser import goto_public
from pawgrab.engine.fetcher import FetchResult, close_sessions
from pawgrab.main import create_app
from pawgrab.models.scrape import PageAction
from pawgrab.queue import manager, records, worker
from pawgrab.utils.url_safety import DomainNotAllowedError, assert_public_url
from tests.conftest import ADMIN, LocalHandler, app_client
from tests.test_monitors import MonitorRedis

_PAGE = "<html><head><title>T</title></head><body><article><p>" + "ordinary words to read here " * 60 + "</p></article></body></html>"


class _Handler(LocalHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/away":
            self.reply(status=302, Location=f"{self.server.base}/secret")
            return
        self.server.seen.append(self.path)
        found = self.path != "/robots.txt"
        self.reply(_PAGE if found else "", 200 if found else 404)


@pytest.fixture
async def site(serve):
    """A local site reachable as localhost and as 127.0.0.1, which count as two domains."""
    await close_sessions()
    yield serve(_Handler)
    await close_sessions()


async def _key(api, **options):
    resp = await api.post("/keys", json={"name": "k", **options}, headers=ADMIN)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"], {"Authorization": f"Bearer {resp.json()['key']}"}


async def test_key_is_shown_once_and_stored_hashed(api, fake_redis):
    created = (await api.post("/keys", json={"name": "ci", "allowed_domains": ["*.Example.com"]}, headers=ADMIN)).json()
    assert created["allowed_domains"] == ["example.com"]
    assert created["key"] not in str(fake_redis.data) and created["key"].split("_", 2)[2] not in str(fake_redis.data)
    listing = await api.get("/keys", headers=ADMIN)
    assert created["key"] not in listing.text and listing.json()["keys"][0]["id"] == created["id"]
    assert "scrape" in listing.json()["available_scopes"] and "keys" not in listing.json()["available_scopes"]


async def test_revoked_expired_and_altered_keys_are_rejected(api, fake_redis):
    key_id, auth = await _key(api)
    assert (await api.get("/crawl", headers=auth)).status_code == 200
    altered = auth["Authorization"][:-1] + ("A" if auth["Authorization"][-1] != "A" else "B")
    assert (await api.get("/crawl", headers={"Authorization": altered})).status_code == 401
    fake_redis.data[f"pawgrab:api_key:{key_id}"]["expires_at"] = "1000"
    assert (await api.get("/crawl", headers=auth)).status_code == 401
    assert (await api.get("/keys", headers=ADMIN)).json()["keys"][0]["expired"] is True
    fake_redis.data[f"pawgrab:api_key:{key_id}"]["expires_at"] = "0"
    assert (await api.delete(f"/keys/{key_id}", headers=ADMIN)).status_code == 200
    assert (await api.get("/crawl", headers=auth)).status_code == 401
    assert (await api.delete(f"/keys/{key_id}", headers=ADMIN)).status_code == 404


async def test_scopes_and_admin_endpoints(api):
    _, everything = await _key(api)
    _, narrow = await _key(api, scopes=["Parse"])
    for method, path in [("GET", "/keys"), ("POST", "/keys"), ("GET", "/dead-letters"), ("GET", "/usage"), ("GET", "/proxy/pool"), ("DELETE", "/index/a.com")]:
        resp = await api.request(method, path, headers=everything, json={"name": "x"} if method == "POST" else None)
        assert (resp.status_code, resp.json()["code"]) == (403, "insufficient_scope"), path
    assert (await api.post("/parse", json={"html": _PAGE}, headers=narrow)).status_code == 200
    denied = await api.get("/crawl", headers=narrow)
    assert (denied.status_code, denied.json()["code"]) == (403, "insufficient_scope")
    assert (await api.get("/health/capabilities", headers=narrow)).status_code == 200


async def test_untagged_routes_are_closed_to_keys(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "api_key", "admin-secret")
    app = create_app()

    @app.get("/new-thing")
    async def new_thing():
        return {}

    async with app_client(app) as c:
        _, auth = await _key(c)
        assert (await c.get("/new-thing", headers=auth)).status_code == 403
        assert (await c.get("/new-thing", headers=ADMIN)).status_code == 200


@pytest.mark.parametrize("body", [{"scopes": ["metrics"]}, {"scopes": ["nope"]}, {"allowed_domains": ["http://a.com"]}, {"blocked_domains": ["a b"]}, {"rate_limit_rpm": 0}])
async def test_bad_key_settings_are_refused(api, body):
    assert (await api.post("/keys", json={"name": "k", **body}, headers=ADMIN)).status_code == 422


async def test_open_server_does_not_hand_out_keys(client, fake_redis):
    assert (await client.post("/keys", json={"name": "k"})).status_code == 409


async def test_unreachable_key_store_fails_closed_for_managed_keys_only(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "admin-secret")
    async with app_client() as c:
        token = "pgk_abcdefabcdef_" + "x" * 43
        assert (await c.post("/parse", json={"html": _PAGE}, headers={"Authorization": f"Bearer {token}"})).status_code == 503
        assert "checks" in (await c.get("/health", headers={"Authorization": f"Bearer {token}"})).json()
        assert (await c.post("/parse", json={"html": _PAGE}, headers=ADMIN)).status_code == 200


async def test_rate_limit_and_concurrency_per_key(api):
    _, slow = await _key(api, rate_limit_rpm=2)
    codes = [(await api.get("/crawl", headers=slow)) for _ in range(3)]
    assert [r.status_code for r in codes] == [200, 200, 429] and codes[0].headers["x-ratelimit-limit"] == "2"
    assert (await api.get("/crawl", headers=ADMIN)).status_code == 200

    _, single = await _key(api, max_concurrency=1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def discover(*args, **kwargs):
        entered.set()
        await release.wait()
        return [], "crawl"

    with patch("pawgrab.api.map.discover_urls", discover):
        first = asyncio.create_task(api.post("/map", json={"url": "https://a.com/"}, headers=single))
        await entered.wait()
        busy = await api.post("/map", json={"url": "https://a.com/"}, headers=single)
        assert (busy.status_code, busy.json()["code"]) == (429, "rate_limited")
        assert (await api.get("/crawl", headers=single)).status_code == 200
        release.set()
        assert (await first).status_code == 200
        assert (await api.post("/map", json={"url": "https://a.com/"}, headers=single)).status_code == 200


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://a.com/x", True),
        ("https://docs.A.com./", True),
        ("https://nota.com/", False),
        ("https://a.com.evil.net/", False),
        ("https://a.com@evil.net/", False),
        ("https://private.a.com/", False),
        ("https://deep.private.a.com/", False),
        ("https://priv%61te.a.com/", False),
        ("https://ｐrivate.a.com/", False),
        ("https://evil.net\\@a.com/", False),
        ("https://evil.net\t.a.com/", False),
        ("https://b\u00fccher.de/", True),
        ("https://xn--bcher-kva.de/", True),
    ],
)
def test_domain_rules(url, ok):
    key = ApiKey(id="k", allowed_domains=("a.com", normalize_domain("bücher.de")), blocked_domains=("private.a.com",))
    assert key.allows(url) is ok


def test_domain_rules_name_the_host_that_is_requested():
    key = ApiKey(id="k", blocked_domains=(normalize_domain("faß.de"),))
    assert not key.allows(str(HttpUrl("https://faß.de/"))) and not key.allows("https://faß.de/") and key.allows("https://fass.de/")
    allowed = ApiKey(id="k", allowed_domains=("a.com",))
    assert not any(allowed.allows(url) for url in ("https://a.com%2fé.evil.net/", "https://a.com%23é.evil.net/", "https://a.com%40é.evil.net/", "https://a.com／.evil.net/"))


async def test_scrape_enforces_domains_on_url_and_redirects(api, site):
    _, auth = await _key(api, allowed_domains=["localhost"])
    ok = await api.post("/scrape", json={"url": f"http://localhost:{site.server_port}/page", "wait_for_js": False}, headers=auth)
    assert ok.status_code == 200 and "ordinary words" in ok.json()["markdown"]
    for url in (f"http://127.0.0.1:{site.server_port}/secret", f"http://localhost:{site.server_port}/away"):
        for path, body in (("/scrape", {"url": url, "wait_for_js": False}), ("/read", {"url": url}), ("/feed", {"url": url})):
            resp = await api.post(path, json=body, headers=auth)
            assert (resp.status_code, resp.json()["code"]) == (403, "domain_not_allowed"), (path, url, resp.text)
    assert "/secret" not in site.seen
    assert (await api.post("/crawl", json={"url": "https://other.com/"}, headers=auth)).status_code == 403
    assert (await api.post("/schedule", json={"url": "https://other.com/", "cron": "* * * * *"}, headers=auth)).status_code == 403


async def test_cached_page_from_a_refused_domain_is_not_served(api, site, fake_redis):
    _, auth = await _key(api, allowed_domains=["localhost"])
    body = {"url": f"http://localhost:{site.server_port}/away", "wait_for_js": False, "cache_ttl": 60}
    assert (await api.post("/scrape", json=body, headers=ADMIN)).status_code == 200
    assert (await api.post("/scrape", json=body, headers=ADMIN)).json()["cache_hit"] is True
    assert (await api.post("/scrape", json=body, headers=auth)).status_code == 403


async def test_cached_page_with_a_refused_frame_is_not_served(api, monkeypatch):
    async def fetch(url, **kwargs):
        if "private" in url:
            return FetchResult("<html><body><p>" + "frame text " * 30 + "</p></body></html>", 200, url)
        return FetchResult('<html><body><p>short page</p><iframe src="https://private.a.com/"></iframe></body></html>', 200, url)

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    _, auth = await _key(api, blocked_domains=["private.a.com"])
    body = {"url": "https://a.com/", "wait_for_js": False, "only_main_content": False, "cache_ttl": 60}
    seen = [(await api.post("/scrape", json=body, headers=who)).json() for who in (ADMIN, auth, ADMIN, auth)]
    assert [("frame text" in page["markdown"], page["cache_hit"]) for page in seen] == [(True, False), (False, False), (True, True), (False, True)]


async def test_queued_jobs_keep_the_limits_of_their_key(api, site, fake_redis):
    key_id, auth = await _key(api, allowed_domains=["localhost"])
    pool = AsyncMock()
    urls = [f"http://localhost:{site.server_port}/page", f"http://localhost:{site.server_port}/away", f"http://127.0.0.1:{site.server_port}/secret"]
    with patch("pawgrab.api.batch.get_arq_pool", AsyncMock(return_value=pool)):
        job_id = (await api.post("/batch/scrape", json={"urls": urls, "wait_for_js": False}, headers=auth)).json()["job_id"]
    await worker.batch_scrape_job({}, *pool.enqueue_job.await_args.args[1:])
    results = {r["url"]: r for r in (await api.get(f"/batch/{job_id}", headers=auth)).json()["results"]}
    assert results[urls[0]]["success"] is True
    assert all("Domain not allowed" in results[u]["error"] for u in urls[1:])
    assert "/secret" not in site.seen and access.current() is None


async def test_jobs_of_a_revoked_key_do_not_run(api, fake_redis):
    key_id, auth = await _key(api)
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock(return_value=AsyncMock())):
        queued = (await api.post("/crawl", json={"url": "https://a.com/"}, headers=auth)).json()["job_id"]
        running = (await api.post("/crawl", json={"url": "https://a.com/"}, headers=auth)).json()["job_id"]
    await manager.begin_run("crawl", running, "run1", 1)
    await api.delete(f"/keys/{key_id}", headers=ADMIN)
    assert await manager.is_cancel_requested("crawl", running)
    with patch.object(worker, "scrape_url", AsyncMock()) as scrape:
        await worker.crawl_job({"job_id": "run2", "job_try": 1}, queued, "https://a.com/", 1, 1, '["markdown"]')
    scrape.assert_not_awaited()
    job = await manager.get_job(queued)
    assert job.status == "failed" and "revoked" in job.error


async def test_keys_see_only_their_own_work(api, fake_redis):
    _, one = await _key(api)
    _, two = await _key(api)
    with patch("pawgrab.api.crawl.get_arq_pool", AsyncMock(return_value=AsyncMock())), patch("pawgrab.api.batch.get_arq_pool", AsyncMock(return_value=AsyncMock())):
        crawl = (await api.post("/crawl", json={"url": "https://a.com/"}, headers=one)).json()["job_id"]
        batch = (await api.post("/batch/scrape", json={"urls": ["https://a.com/"]}, headers=one)).json()["job_id"]
        extract = (await api.post("/batch/extract", json={"urls": ["https://a.com/"], "strategy": "css", "selectors": {"t": "p"}}, headers=one)).json()["job_id"]
        own = (await api.post("/crawl", json={"url": "https://b.com/"}, headers=ADMIN)).json()["job_id"]
        assert (await api.post("/crawl", json={"url": "https://a.com/", "resume_job_id": crawl}, headers=two)).status_code == 404
    schedule = (await api.post("/schedule", json={"url": "https://a.com/", "cron": "0 * * * *"}, headers=one)).json()["schedule_id"]
    session = (await api.post("/session", json={}, headers=one)).json()["session_id"]
    paths = [f"/crawl/{crawl}", f"/crawl/{crawl}/stream", f"/batch/{batch}", f"/batch/extract/{extract}", f"/schedule/{schedule}"]
    for path in paths:
        assert (await api.get(path, headers=two)).status_code == 404, path
        if not path.endswith("stream"):
            assert (await api.delete(path, headers=two)).status_code == 404, path
            assert (await api.get(path, headers=one)).status_code == 200, path
            assert (await api.get(path, headers=ADMIN)).status_code == 200, path
    assert (await api.get(f"/session/{session}", headers=two)).status_code == 404
    assert (await api.put(f"/session/{session}", json={"cookies": {"a": "b"}}, headers=two)).status_code == 404
    with patch("pawgrab.api.session.close_browser_session", AsyncMock()) as close:
        assert (await api.delete(f"/session/{session}", headers=two)).status_code == 404
        close.assert_not_awaited()
        assert (await api.delete(f"/session/{session}", headers=one)).status_code == 200
    assert (await api.get(f"/crawl/{own}", headers=one)).status_code == 404
    listed = [[j["job_id"] for j in (await api.get("/crawl", headers=who)).json()["jobs"]] for who in (one, two)]
    assert listed == [[crawl], []] and (await api.get("/crawl", headers=ADMIN)).json()["total"] == 2
    assert (await api.get("/schedules", headers=two)).json()["total"] == 0 and (await api.get("/schedules", headers=ADMIN)).json()["total"] == 1
    status = (await api.get("/queue/status", headers=one)).json()
    assert status["jobs"] == {"crawl": {"queued": 1}, "batch": {"queued": 1}, "batch_extract": {"queued": 1}, "agent": {}} and status["waiting"] is None
    assert (await api.get("/queue/status", headers=ADMIN)).json()["jobs"]["crawl"] == {"queued": 2}


async def test_another_keys_session_is_not_used_for_a_scrape(fake_redis):
    with access.acting_as(ApiKey(id="one")):
        session_id = await sessions.create_session()
    with access.acting_as(ApiKey(id="two")):
        assert await sessions.get_session(session_id) is None


async def test_live_sessions_belong_to_their_key(monkeypatch):
    page = MagicMock(is_closed=lambda: False)
    monkeypatch.setitem(
        live_session._LIVE,
        "s1",
        {
            "page": page,
            "pool": AsyncMock(),
            "busy": 0,
            "last_used": 9e12,
            "expires": 9e12,
            "idle_ttl": None,
            "owner": "one",
            "key": None,
            "guard": None,
            "profile": None,
            "profile_lock": None,
            "lock": asyncio.Lock(),
        },
    )
    with access.acting_as(ApiKey(id="two")):
        assert not live_session.exists("s1") and await live_session.close("s1") is False
    with access.acting_as(ApiKey(id="one")):
        assert live_session.exists("s1") and await live_session.close("s1") is True


async def test_schedules_run_for_their_key_and_stop_with_it(fake_redis):
    key, _ = await api_keys.create(name="k", scopes=[], allowed_domains=[], blocked_domains=[], rate_limit_rpm=None, max_concurrency=None, expires_at=None)
    with access.acting_as(key):
        schedule = await scheduler.create_schedule(url="https://a.com/", cron="* * * * *")
    fake_redis.data[f"pawgrab:schedule:{schedule}"]["next_run"] = "1"
    pool = AsyncMock()
    assert await scheduler.run_due_schedules(pool) == 1
    assert await records.get_field("crawl", pool.enqueue_job.await_args.args[1], "owner") == key.id
    await api_keys.revoke(key.id)
    fake_redis.data[f"pawgrab:schedule:{schedule}"].update(next_run="2", last_job_id="")
    assert await scheduler.run_due_schedules(pool) == 0


async def test_index_and_search_leave_out_refused_domains(fake_redis, monkeypatch):
    text = "pawgrab reads pages"
    await index.upsert("https://a.com/", text)
    await index.upsert("https://a.com/moved", text + " elsewhere", final_url="https://b.com/")
    await index.upsert("https://b.com/", text + " too")
    from pawgrab.engine import search_provider

    async def engine(name, query, *args):
        return search_provider.EngineResult(results=[{"title": u, "url": u, "content": ""} for u in ("https://b.com/", "https://a.com/")]), 1.0

    monkeypatch.setattr(search_provider, "_run_engine", engine)
    monkeypatch.setattr(search_provider, "_instant_answers", AsyncMock(return_value=([], [{"url": "https://b.com/", "content": "x"}])))
    with access.acting_as(ApiKey(id="k", blocked_domains=("b.com",))):
        assert [h["url"] for h in await index.search("pawgrab")] == ["https://a.com/"]
        assert await index.get("https://a.com/moved") is None
        found = await search_provider.search("q", num_results=1)
    assert [r["link"] for r in found["results"]] == ["https://a.com/"] and found["infoboxes"] == []
    assert len(await index.search("pawgrab")) == 3


async def test_browser_redirect_hops_are_checked():
    first = MagicMock(url="https://a.com/", redirected_from=None)
    hop = MagicMock(url="https://b.com/hop", redirected_from=first)
    last = MagicMock(url="https://a.com/end", redirected_from=hop)
    page = MagicMock(goto=AsyncMock(return_value=MagicMock(request=last)))
    with access.acting_as(ApiKey(id="k", allowed_domains=("a.com",))), pytest.raises(DomainNotAllowedError):
        await goto_public(page, "https://a.com/")
    await goto_public(page, "https://a.com/")


async def test_actions_cannot_pass_through_a_refused_domain():
    listeners = []
    page = AsyncMock(url="https://a.com/", on=lambda event, handler: listeners.append(handler), remove_listener=lambda event, handler: listeners.remove(handler))

    async def click(*args, **kwargs):
        for url in ("https://b.com/", "https://a.com/"):
            for handler in listeners:
                handler(MagicMock(url=url, parent_frame=None))

    page.click = click
    actions = [PageAction(type="click", selector="a"), PageAction(type="execute_js", text="1")]
    with patch.object(settings, "humanize_interactions", False):
        with access.acting_as(ApiKey(id="k", blocked_domains=("b.com",))), pytest.raises(DomainNotAllowedError):
            await run_actions(page, actions, 5000)
        page.evaluate.assert_not_awaited()
        assert not listeners and await run_actions(page, actions, 5000) == []


async def test_page_slots_are_shared_by_the_jobs_of_a_key():
    peak = running = 0

    async def page():
        nonlocal peak, running
        async with worker._slot({}):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1

    with access.acting_as(ApiKey(id="k", max_concurrency=2)):
        await asyncio.gather(*(page() for _ in range(6)))
    assert peak == 2


async def test_domain_limits_do_not_cover_requests_the_caller_did_not_aim():
    with access.acting_as(ApiKey(id="k", allowed_domains=("a.com",))):
        await assert_public_url("https://cdn.net/x.js", target=False)
        with pytest.raises(DomainNotAllowedError):
            await assert_public_url("https://cdn.net/x.js")


async def test_monitors_belong_to_their_key(api, monkeypatch):
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=MonitorRedis()))
    monkeypatch.setattr("pawgrab.api.monitors.get_arq_pool", AsyncMock())
    monkeypatch.setattr(settings, "allow_private_urls", True)
    key_id, mine = await _key(api, allowed_domains=["example.com"])
    _, other = await _key(api)
    created = await api.post("/monitors", json={"name": "m", "target": {"type": "page", "url": "https://example.com/"}}, headers=mine)
    assert created.status_code == 201, created.text
    path = f"/monitors/{created.json()['monitor_id']}"
    run_id = created.json()["active_run_id"]
    for method, url in [
        ("GET", path),
        ("PATCH", path),
        ("DELETE", path),
        ("POST", f"{path}/run"),
        ("GET", f"{path}/runs"),
        ("GET", f"{path}/runs/{run_id}"),
        ("GET", f"{path}/changes"),
    ]:
        resp = await api.request(method, url, json={"name": "x"} if method == "PATCH" else None, headers=other)
        assert resp.status_code == 404, (method, url, resp.text)
    assert (await api.get("/monitors", headers=other)).json()["total"] == 0
    assert (await api.get("/monitors", headers=mine)).json()["total"] == (await api.get("/monitors", headers=ADMIN)).json()["total"] == 1
    assert (await api.post("/monitors", json={"name": "m", "target": {"type": "page", "url": "https://other.com/"}}, headers=mine)).status_code == 403

    seen = []

    async def check(monitor, snapshot, pools):
        seen.append(access.owner_id())
        return {"snapshot": {}}

    monkeypatch.setattr(monitors, "_check", check)
    await monitors.execute_run(path.rpartition("/")[2], run_id, browser_pool=None, proxy_pool=None)
    assert seen == [key_id]
    run_id = (await api.post(f"{path}/run", headers=mine)).json()["run_id"]
    await api.delete(f"/keys/{key_id}", headers=ADMIN)
    await monitors.execute_run(path.rpartition("/")[2], run_id, browser_pool=None, proxy_pool=None)
    assert seen == [key_id]
    assert (await api.get(f"{path}/runs/{run_id}", headers=ADMIN)).json()["error"]["code"] == "invalid_api_key"


async def test_browser_profiles_belong_to_their_key(api, fake_redis):
    key_id, mine = await _key(api)
    _, other = await _key(api)
    cookies = {"cookies": [{"name": "sid", "value": "s3cret", "domain": "example.com"}]}
    for headers in (mine, ADMIN):
        assert (await api.put("/browser/profiles/site", json=cookies, headers=headers)).status_code == 200
    assert (await api.get("/browser/profiles/site", headers=other)).status_code == 404
    assert (await api.delete("/browser/profiles/site", headers=other)).status_code == 404
    assert (await api.get("/browser/profiles", headers=other)).json()["total"] == 0
    assert (await api.post("/scrape", json={"url": "https://example.com/", "profile": "site"}, headers=other)).status_code == 404
    for body in ({"url": "https://example.com/", "scrape_options": {"profile": "site"}}, {"url": "https://example.com/", "profile": "site"}):
        assert (await api.post("/crawl", json=body, headers=other)).status_code == 404
    assert (await api.post("/batch/scrape", json={"urls": ["https://example.com/"], "scrape_options": {"profile": "site"}}, headers=other)).status_code == 404
    await api.delete(f"/keys/{key_id}", headers=ADMIN)
    assert not [key for key in fake_redis.data if key_id in key and "profile" in key]
    assert (await api.get("/browser/profiles/site", headers=ADMIN)).status_code == 200


async def test_a_closing_session_saves_to_the_profile_of_its_key(fake_redis):
    page = MagicMock(url="https://example.com/")
    page.context.storage_state = AsyncMock(return_value={"cookies": [], "origins": []})
    page.is_closed = lambda: False
    page.content = AsyncMock(return_value="<p>x</p>")
    pool = MagicMock(new_isolated_page=AsyncMock(return_value=page), release_isolated_page=AsyncMock())
    fake_redis.data["pawgrab:api_key:aaa"] = {"id": "aaa"}
    with access.acting_as(ApiKey(id="aaa")):
        sid, _ = await live_session.start(pool, None, 1000, [], profile="site", save_profile=True)
    with access.acting_as(ApiKey(id="bbb")):
        assert live_session.listing() == []
        with pytest.raises(KeyError):
            live_session.describe(sid)
        assert await live_session.end(sid) is None
        live_session._LIVE[sid]["expires"] = 0
        live_session._reap()
        await asyncio.gather(*live_session._closing)
        assert (await profiles.list_profiles())[1] == 0
    with access.acting_as(ApiKey(id="aaa")):
        assert (await profiles.info("site"))["in_use"] is False


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/brand", {"url": "https://blocked.com/"}),
        ("/styleguide", {"domain": "blocked.com"}),
        ("/logo/blocked.com", None),
        ("/extract/site", {"url": "https://pypi.org/project/x/"}),
    ],
)
async def test_site_data_endpoints_respect_domain_limits(api, monkeypatch, path, body):
    """A stored answer, or an API that serves the site's data, must not get around the limits."""
    monkeypatch.setattr("pawgrab.api.brand.get_cached", AsyncMock(return_value={"data": "", "mime": "image/png"}))
    _, mine = await _key(api, blocked_domains=["blocked.com", "pypi.org"])
    resp = await api.request("POST" if body else "GET", path, json=body, headers=mine)
    assert (resp.status_code, resp.json()["code"]) == (403, "domain_not_allowed")


async def test_only_outcomes_are_kept_in_the_delivery_log(fake_redis, monkeypatch):
    sent = []

    async def attempt(url, payload, owner, delivery_id):
        sent.append((payload["event"], owner))
        return {"at": 0, "status_code": 200, "error": None, "duration_ms": 1.0, "accepted": True, "retryable": False}

    monkeypatch.setattr(webhook, "_attempt", attempt)
    with access.acting_as(ApiKey(id="aaa")):
        for event in ("page", "completed"):
            assert await webhook.send_webhook("https://a.com/", job_id="j", job_type="crawl", status="completed", event=event, data={"big": "x"})
        deliveries, total = await webhook_log.search()
    assert sent == [("page", "aaa"), ("completed", "aaa")] and total == 1
    assert deliveries[0]["payload"]["event"] == "completed"
