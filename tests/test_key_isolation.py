from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pawgrab.ai.output import LLMNotConfiguredError, api_error
from pawgrab.engine import access, api_keys, live_session, scheduler
from pawgrab.engine.fetcher import FetchResult
from tests.conftest import ADMIN, app_client
from tests.test_access_keys import _key

_TEXT = "<p>" + "ordinary words to read here " * 60 + "</p>"


@pytest.fixture
def pages(monkeypatch):
    """Pages served by a fake fetch, as url: (final url, html), with the options each was fetched with."""
    served = MagicMock(html={}, calls=[])

    async def fetch(url, **options):
        served.calls.append((url, options))
        final_url, html = served.html[url]
        return FetchResult(html, 200, final_url)

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fetch)
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    return served


@pytest.mark.parametrize(("host", "headers", "cookies"), [("b.com", {"X-Plain": "1"}, None), ("a.com", {"X-Plain": "1", "Authorization": "S"}, {"sid": "1"})])
async def test_credentials_do_not_follow_next_links_to_another_site(client, pages, host, headers, cookies):
    first, second = f"https://{host}/1", f"https://{host}/2"
    pages.html = {"https://a.com/": (first, f'<html><head><link rel="next" href="{second}"></head><body>{_TEXT}</body></html>'), second: (second, _TEXT)}
    body = {"url": "https://a.com/", "wait_for_js": False, "follow_next": 2, "headers": {"X-Plain": "1", "Authorization": "S"}, "cookies": {"sid": "1"}}
    assert (await client.post("/scrape", json=body)).status_code == 200
    (_, _), (url, options) = pages.calls
    assert (url, options["headers"], options["cookies"]) == (second, headers, cookies)


async def test_text_from_a_refused_host_does_not_reach_the_index(api, pages):  # noqa: F811
    pages.html = {
        "https://a.com/": ("https://a.com/", '<p>short page</p><iframe src="https://private.a.com/"></iframe>'),
        "https://private.a.com/": ("https://private.a.com/", "<html><body><p>" + "zebra text " * 30 + "</p></body></html>"),
        "https://a.com/1": ("https://a.com/1", f'<html><head><link rel="next" href="https://a.com/2"></head><body>{_TEXT}</body></html>'),
        "https://a.com/2": ("https://private.a.com/2", "<html><body><p>" + "zebra text " * 60 + "</p></body></html>"),
    }
    _, auth = await _key(api, blocked_domains=["private.a.com"])
    for url in ("https://a.com/", "https://a.com/1"):
        scraped = await api.post("/scrape", json={"url": url, "wait_for_js": False, "follow_next": 1}, headers=ADMIN)
        assert "zebra" in scraped.json()["markdown"]
    found = await api.post("/index/search", json={"query": "zebra", "include_content": True}, headers=auth)
    assert found.json()["total"] == 0


async def test_a_key_id_does_not_use_up_the_rate_limit_of_its_key(api):  # noqa: F811
    key_id, auth = await _key(api, rate_limit_rpm=3)
    assert (await api.get("/crawl", headers=auth)).status_code == 200
    for _ in range(4):
        assert (await api.get("/crawl", headers={"Authorization": f"Bearer {key_id}"})).status_code == 401
    assert (await api.get("/crawl", headers=auth)).headers["X-RateLimit-Limit"] == "3"


@pytest.mark.parametrize("elsewhere", [False, True])
async def test_revoking_a_key_ends_its_live_sessions_without_saving(api, fake_redis, elsewhere):  # noqa: F811
    key_id, _ = await _key(api)
    page = MagicMock(url="about:blank", is_closed=lambda: False)
    page.context.storage_state = AsyncMock(return_value={"cookies": [], "origins": []})
    pool = MagicMock(new_isolated_page=AsyncMock(return_value=page), release_isolated_page=AsyncMock())
    with access.acting_as(await api_keys.get(key_id)):
        session_id, _ = await live_session.start(pool, None, 1000, [], profile="site", save_profile=True)
    if elsewhere:
        await api_keys.revoke(key_id)
        await live_session.end(session_id)
    else:
        assert (await api.delete(f"/keys/{key_id}", headers=ADMIN)).status_code == 200
    assert session_id not in live_session._LIVE
    pool.release_isolated_page.assert_awaited_once()
    assert not [key for key in fake_redis.data if key_id in key and "profile" in key]


def test_a_rejected_provider_key_is_not_quoted():
    refused = Exception("Incorrect API key provided: sk-ab***wxyz")
    refused.status_code = 401
    error = api_error("OpenAI", refused)
    assert isinstance(error, LLMNotConfiguredError) and "wxyz" not in str(error)


async def test_failed_shortcuts_do_not_log_the_url(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr("pawgrab.main.logger", log)
    with patch("pawgrab.api.shortcuts.scrape", side_effect=KeyError("x")):
        async with app_client() as c:
            assert (await c.get("/r/https://example.com/reset/s3cret-path")).status_code == 500
    assert log.error.call_args.kwargs["path"] == "/r/..." and "s3cret" not in str(log.mock_calls)


@pytest.mark.parametrize("field", ["cookies", "headers"])
async def test_a_session_cannot_hold_megabytes(client, fake_redis, field):
    assert (await client.post("/session", json={field: {"a": "x" * 1_100_000}})).status_code == 422
    assert not [key for key in fake_redis.data if "session" in key]


async def test_schedules_are_limited_per_key(fake_redis, monkeypatch):
    monkeypatch.setattr(scheduler, "_MAX_SCHEDULES", 1)
    for owner in ("one", "two"):
        with access.acting_as(access.ApiKey(id=owner)):
            await scheduler.create_schedule(url="https://a.com/", cron="* * * * *")
            with pytest.raises(ValueError, match="limit of 1"):
                await scheduler.create_schedule(url="https://a.com/", cron="* * * * *")
