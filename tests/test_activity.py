from unittest.mock import AsyncMock

from pawgrab.engine import activity
from tests.conftest import ADMIN


async def _activity(api, headers=ADMIN, **params):
    resp = await api.get("/activity", params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_requests_are_logged_without_secrets_and_filtered(api, fake_redis):
    secret = {"url": "http://user:hunter2@10.0.0.1/path?token=s3cret", "headers": {"X-Api": "topsecret"}}
    await api.post("/scrape", json=secret, headers={**ADMIN, "X-Pawgrab-Tags": "nightly, team:a,bad tag,nightly"})
    await api.post("/parse", json={"html": "<p>private body</p>"}, headers=ADMIN)
    await api.get("/nope", headers=ADMIN)
    await api.get("/crawl", headers={"Authorization": "Bearer wrong"})
    log = await _activity(api)
    assert [(e["method"], e["endpoint"], e["status"]) for e in log["requests"]] == [("POST", "/parse", 200), ("POST", "/scrape", 400)]
    scrape = log["requests"][1]
    assert scrape["target_hosts"] == ["10.0.0.1"] and scrape["tags"] == ["nightly", "team:a"] and scrape["key_id"] == "admin" and scrape["duration_ms"] > 0
    stored = str(fake_redis.data["pawgrab:activity"])
    assert not any(word in stored for word in ("hunter2", "s3cret", "topsecret", "private body", "admin-secret", "wrong"))
    for filters in ({"tag": "nightly"}, {"host": "10.0.0.1"}, {"status": 400}, {"errors_only": True}, {"endpoint": "/scrape"}):
        found = await _activity(api, **filters)
        assert [e["endpoint"] for e in found["requests"]] == ["/scrape"], filters


async def test_log_is_paginated_and_bounded(api, monkeypatch, fake_redis):
    monkeypatch.setattr(activity, "_MAX_ENTRIES", 5)
    for _ in range(8):
        await api.get("/index/stats", headers=ADMIN)
        await activity._entries()
    first, second = await _activity(api, limit=3, endpoint="/index/stats"), await _activity(api, limit=3, page=2)
    assert first["has_next"] and len(first["requests"]) == 3 and len(fake_redis.data["pawgrab:activity"]) == 5
    assert second["total"] == 5 and not second["has_next"]


async def test_a_key_sees_only_its_own_requests(api):
    created = (await api.post("/keys", json={"name": "k"}, headers=ADMIN)).json()
    auth = {"Authorization": f"Bearer {created['key']}"}
    await api.get("/index/stats", headers=auth)
    mine = await _activity(api, headers=auth, key_id="admin")
    assert [(e["endpoint"], e["key_id"]) for e in mine["requests"]] == [("/index/stats", created["id"])]


async def test_refused_hosts_are_logged(api):
    created = (await api.post("/keys", json={"name": "k", "allowed_domains": ["example.com"]}, headers=ADMIN)).json()
    refused = await api.post("/crawl", json={"url": "https://other.com/"}, headers={"Authorization": f"Bearer {created['key']}"})
    log = await _activity(api, key_id=created["id"], host="other.com")
    assert refused.status_code == 403 and [e["status"] for e in log["requests"]] == [403]


async def test_hosts_of_a_batch_are_logged(api, monkeypatch):
    monkeypatch.setattr("pawgrab.api.batch.get_arq_pool", AsyncMock(return_value=AsyncMock()))
    urls = ["https://a.com/1", "https://a.com/2", "https://b.com/"]
    await api.post("/batch/scrape", json={"urls": urls}, headers=ADMIN)
    await api.post("/batch/extract", json={"urls": urls, "strategy": "css", "selectors": {"t": "p"}}, headers=ADMIN)
    log = await _activity(api, host="a.com")
    assert [e["target_hosts"] for e in log["requests"]] == [["a.com", "b.com"]] * 2


async def test_log_works_without_redis_and_on_an_open_server(client):
    activity._local.clear()
    await client.get("/index/stats")
    log = await _activity(client, headers={})
    assert log["requests"][0]["endpoint"] == "/index/stats" and log["requests"][0]["key_id"] is None


async def test_cache_hits_are_marked(api, monkeypatch):
    from pawgrab.engine.fetcher import FetchResult

    page = "<html><body><article><p>" + "ordinary words to read here " * 60 + "</p></article></body></html>"
    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", AsyncMock(return_value=FetchResult(page, 200, "https://a.com/")))
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    for _ in range(2):
        await api.post("/scrape", json={"url": "https://a.com/", "cache_ttl": 60}, headers=ADMIN)
    assert [e["cache_hit"] for e in (await _activity(api, endpoint="/scrape"))["requests"]] == [True, False]
