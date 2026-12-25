import json

import pytest

from pawgrab.config import settings
from pawgrab.engine import profiles
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.exceptions import PawgrabError
from pawgrab.models.crawl import CrawlRequest
from pawgrab.models.scrape import ScrapeRequest


def _cookie(name="sid", value="S3CRET", domain="shop.test", path="/", **kw):
    return {"name": name, "value": value, "domain": domain, "path": path, "expires": -1, "httpOnly": False, "secure": False, "sameSite": "Lax", **kw}


BODY = {
    "cookies": [{"name": "sid", "value": "S3CRET", "domain": ".shop.test"}],
    "local_storage": {"https://shop.test": {"token": "L0CAL"}},
    "description": "the shop",
}


async def test_api_saves_lists_and_deletes_without_showing_secrets(client, fake_redis):
    saved = await client.put("/browser/profiles/shop", json=BODY)
    assert saved.status_code == 200, saved.text
    info = saved.json()
    assert info["domains"] == ["shop.test"] and info["cookie_count"] == info["local_storage_count"] == 1
    assert info["description"] == "the shop" and not info["in_use"] and not info["encrypted"]
    listed = await client.get("/browser/profiles")
    assert listed.json()["profiles"] == [info] and listed.json()["total"] == 1
    for response in (saved, listed, await client.get("/browser/profiles/shop")):
        assert "S3CRET" not in response.text and "L0CAL" not in response.text
    assert (await client.delete("/browser/profiles/shop")).status_code == 200
    assert (await client.get("/browser/profiles/shop")).status_code == 404
    assert (await client.delete("/browser/profiles/shop")).status_code == 404


@pytest.mark.parametrize(
    "cookie",
    [
        {"name": "a", "value": "x; Domain=evil.test", "domain": "shop.test"},
        {"name": "a", "value": "x\r\nX-Evil: 1", "domain": "shop.test"},
        {"name": "a", "value": "x", "domain": "com"},
        {"name": "a", "value": "x", "domain": "https://shop.test"},
        {"name": "a", "value": "x", "domain": "shop.test", "same_site": "None"},
        {"name": "__Secure-a", "value": "x", "domain": "shop.test"},
        {"name": "__Host-a", "value": "x", "domain": ".shop.test", "secure": True},
        {"name": "n" * 200, "value": "x" * 4000, "domain": "shop.test"},
        {"name": "__Http-a", "value": "x", "domain": "shop.test", "secure": True},
        {"name": "a", "value": " x", "domain": "shop.test"},
        {"name": "a", "value": "x", "domain": "1.2.3"},
        {"name": "a", "value": "x", "domain": "shop.test", "expires": 1_800_000_000_000},
    ],
)
async def test_cookies_a_browser_would_refuse_are_a_422(client, fake_redis, cookie):
    response = await client.put("/browser/profiles/shop", json={"cookies": [cookie]})
    assert response.status_code == 422
    assert not any("profile" in key for key in fake_redis.data)


@pytest.mark.parametrize(
    "origin", ["https://a.test:99999", "https://a.test:0", "https://a b.test", "https://a|b.test", "https://a.test\\x", "https://u@a.test", "https://a.test/x", "ftp://a.test"]
)
async def test_origins_a_browser_would_refuse_are_a_422(client, fake_redis, origin):
    assert (await client.put("/browser/profiles/shop", json={"local_storage": {origin: {"k": "v"}}})).status_code == 422


async def test_origins_are_stored_as_a_browser_writes_them(client, fake_redis):
    await client.put("/browser/profiles/shop", json={"local_storage": {"HTTPS://Shop.test:443/": {"k": "v"}, "http://shop.test:8080": {"k": "v"}}})
    assert [o["origin"] for o in (await profiles.load("shop"))["origins"]] == ["https://shop.test", "http://shop.test:8080"]


@pytest.mark.parametrize("name", ["a:lock", "-a", "a%20b", "x" * 65])
async def test_bad_profile_names_are_refused(client, fake_redis, name):
    assert (await client.put(f"/browser/profiles/{name}", json={})).status_code == 422


async def test_state_is_encrypted_with_a_key_and_unreadable_with_another(client, fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "profile_encryption_key", "one")
    assert (await client.put("/browser/profiles/shop", json=BODY)).json()["encrypted"] is True
    assert "S3CRET" not in json.dumps(fake_redis.data) and "L0CAL" not in json.dumps(fake_redis.data)
    assert (await profiles.load("shop"))["cookies"][0]["value"] == "S3CRET"
    for key in ("two", ""):
        monkeypatch.setattr(settings, "profile_encryption_key", key)
        with pytest.raises(PawgrabError) as refused:
            await profiles.load("shop")
        assert refused.value.status_code == 409


async def test_state_moved_to_another_profile_does_not_decrypt(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "profile_encryption_key", "one")
    await profiles.put("a", {"cookies": [_cookie()]})
    fake_redis.data["pawgrab:profile:b"] = dict(fake_redis.data["pawgrab:profile:a"])
    with pytest.raises(PawgrabError):
        await profiles.load("b")


async def test_only_one_writer_at_a_time(client, fake_redis):
    token = await profiles.lock("shop")
    assert (await client.put("/browser/profiles/shop", json=BODY)).status_code == 409
    assert (await client.delete("/browser/profiles/shop")).status_code == 409
    await profiles.unlock("shop", "someone else")
    assert (await client.put("/browser/profiles/shop", json=BODY)).status_code == 409
    await profiles.unlock("shop", token)
    assert (await client.put("/browser/profiles/shop", json=BODY)).status_code == 200


async def test_a_lost_lock_cannot_overwrite_the_new_owner(fake_redis):
    old = await profiles.lock("shop")
    fake_redis.data.clear()
    await profiles.renew("shop", old, 60)
    await profiles.save("shop", {"cookies": [_cookie()]}, old)
    fake_redis.data.pop("pawgrab:profile:shop:lock")
    new = await profiles.lock("shop")
    await profiles.renew("shop", old, 60)
    with pytest.raises(PawgrabError):
        await profiles.save("shop", {}, old)
    await profiles.save("shop", {}, new)


async def test_oversized_state_is_refused(fake_redis):
    big = {"origins": [{"origin": "https://a.test", "localStorage": [{"name": "k", "value": "x" * 2_100_000}]}]}
    with pytest.raises(PawgrabError) as refused:
        await profiles.put("big", big)
    assert refused.value.status_code == 413
    assert (await profiles.list_profiles())[1] == 0


@pytest.mark.parametrize(
    "cookie,url,sent",
    [
        (_cookie(domain=".shop.test"), "https://www.shop.test/", True),
        (_cookie(domain=".shop.test"), "https://shop.test/", True),
        (_cookie(domain="shop.test"), "https://www.shop.test/", False),
        (_cookie(domain=".shop.test"), "https://evilshop.test/", False),
        (_cookie(domain=".shop.test"), "https://shop.test.evil.test/", False),
        (_cookie(path="/app"), "https://shop.test/app/x", True),
        (_cookie(path="/app"), "https://shop.test/apple", False),
        (_cookie(secure=True), "http://shop.test/", False),
        (_cookie(expires=100), "https://shop.test/", False),
    ],
)
def test_cookies_only_go_where_a_browser_would_send_them(cookie, url, sent):
    assert bool(profiles.cookies_for_url({"cookies": [cookie]}, url)) is sent


async def test_scrape_with_an_unknown_profile_is_a_404(client, fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "respect_robots", False)
    response = await client.post("/scrape", json={"url": "https://shop.test/", "profile": "nope"})
    assert response.status_code == 404
    assert (await client.post("/crawl", json={"url": "https://shop.test/", "profile": "nope"})).status_code == 404


async def test_scrape_with_a_profile_says_when_redis_is_down(client, monkeypatch):
    monkeypatch.setattr(settings, "respect_robots", False)
    response = await client.post("/scrape", json={"url": "https://shop.test/", "profile": "shop"})
    assert response.status_code == 503 and response.json()["code"] == "queue_unavailable"


async def test_monitoring_with_a_profile_is_never_compared_with_the_public_page(fake_redis, monkeypatch):
    from pawgrab.engine import scrape_service
    from pawgrab.engine.fetcher import FetchResult

    async def _fetch(url, **kw):
        text = "PRIVATE balance" if kw["cookies"] else "Please sign in"
        return FetchResult(html=f"<html><body><article><h1>Account</h1><p>{text}</p></article></body></html>", status_code=200, url=url)

    monkeypatch.setattr(settings, "respect_robots", False)
    monkeypatch.setattr(scrape_service, "fetch_page", _fetch)
    await profiles.put("shop", {"cookies": [_cookie()]})
    url = "https://shop.test/monitored"
    await scrape_url(url, profile="shop", monitor=True)
    public = await scrape_url(url, monitor=True)
    assert public.diff.change_type == "added" and "PRIVATE" not in public.model_dump_json()
    assert (await scrape_url(url, profile="shop", monitor=True)).diff.change_type == "unchanged"


async def test_http_scrape_sends_matching_cookies_and_shares_nothing(fake_redis, monkeypatch):
    from pawgrab.engine import scrape_service
    from pawgrab.engine.fetcher import FetchResult

    sent, stored = [], []

    async def _fetch(url, **kw):
        sent.append(kw["cookies"])
        return FetchResult(html="<html><body><article><h1>Account</h1><p>member area</p></article></body></html>", status_code=200, url=url)

    async def _remember(*args, **kw):
        stored.append(args)

    monkeypatch.setattr(settings, "respect_robots", False)
    monkeypatch.setattr(scrape_service, "fetch_page", _fetch)
    monkeypatch.setattr(scrape_service, "set_cached", _remember)
    monkeypatch.setattr(scrape_service.content_index, "upsert", _remember)
    await profiles.put("shop", {"cookies": [_cookie(domain=".shop.test"), _cookie("other", domain="bank.test")]})
    await scrape_url("https://shop.test/", profile="shop", cookies={"mine": "1"})
    await scrape_url("https://elsewhere.test/", profile="shop")
    assert sent == [{"sid": "S3CRET", "mine": "1"}, None]
    assert not stored


def test_profile_and_session_id_exclude_each_other():
    with pytest.raises(ValueError, match="not both"):
        ScrapeRequest(url="https://a.test", profile="p", session_id="s")
    assert CrawlRequest(url="https://a.test", profile="p").profile == "p"
