import asyncio
import time

import pytest
from pydantic import ValidationError

from pawgrab.engine.adblock import block_ad_request
from pawgrab.engine.emulation import Emulation
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.fingerprint import build_profile
from pawgrab.engine.network_capture import ResponseRecorder, decode_body, redact_headers, url_matches
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.models.render import RenderOptions
from pawgrab.models.scrape import ScrapeRequest

URL = "https://example.com/"
CLIP = {"x": 0, "y": 0, "width": 10, "height": 10}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"wait_until": "load", "wait_for_js": False}, "'wait_until' needs the browser"),
        ({"mobile": True, "viewport": {"width": 800, "height": 600}}, "'mobile' and 'viewport'"),
        ({"mobile": True, "session_id": "s"}, "'mobile' and 'session_id'"),
        ({"pdf_options": {}}, "'pdf_options' needs pdf=true"),
        ({"screenshot_options": {}}, "'screenshot_options' needs screenshot=true"),
        ({"screenshot": True, "screenshot_options": {"selector": "h1", "clip": CLIP}}, "'selector' and 'clip'"),
        ({"screenshot": True, "screenshot_options": {"quality": 80}}, "'quality' needs format"),
        ({"screenshot": True, "screenshot_fullpage": True, "screenshot_options": {"clip": CLIP}}, "'screenshot_fullpage' cannot be combined"),
        ({"screenshot": True, "monitor": True, "screenshot_options": {"format": "webp"}}, "webp"),
        ({"screenshot": True, "screenshot_options": {"clip": {**CLIP, "width": 16_000, "height": 16_000}}}, "megapixels"),
        ({"screenshot": True, "screenshot_options": {"selector": "h1["}}, "selector"),
        ({"screenshot": True, "screenshot_options": {"typo": 1}}, "typo"),
        ({"viewport": {"width": 100_000, "height": 600}}, "width"),
        ({"network_urls": []}, "network_urls"),
        ({"network_urls": ["*"] * 11}, "network_urls"),
        ({"wait_for_selector": ""}, "wait_for_selector"),
    ],
)
async def test_contradicting_options_are_a_clear_422(client, body, message):
    resp = await client.post("/scrape", json={"url": URL, **body})
    assert resp.status_code == 422
    assert message in resp.text


async def test_options_need_a_browser(client, monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr("pawgrab.api.scrape.try_browser_pool", _none)
    resp = await client.post("/scrape", json={"url": URL, "block_ads": True})
    assert resp.status_code == 503


def test_defaults_ask_for_nothing():
    assert ScrapeRequest(url=URL, screenshot=True, mobile=False).requested() == {}
    assert ScrapeRequest(url=URL, screenshot=True, screenshot_options={}).requested()
    with pytest.raises(ValidationError):
        RenderOptions(color_scheme="sepia")


async def test_cache_keeps_options_apart(monkeypatch):
    store, fetched = {}, []

    async def _fetch(url, **kwargs):
        fetched.append(kwargs["render"])
        return FetchResult(html=f"<html><body><main><p>{'word ' * 60}</p></main></body></html>", status_code=200, url=url, used_browser=True, incomplete=len(fetched) == 5)

    async def _get(url, params):
        return store.get(repr(params))

    async def _set(url, params, value, ttl=None):
        store[repr(params)] = value

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", _fetch)
    monkeypatch.setattr("pawgrab.engine.scrape_service.get_cached", _get)
    monkeypatch.setattr("pawgrab.engine.scrape_service.set_cached", _set)

    async def _scrape(**options):
        return (await scrape_url(URL, screenshot=True, cache_ttl=60, save=False, browser_pool=object(), render=RenderOptions(**options))).cache_hit

    variants = [{}, {"color_scheme": "dark"}, {"color_scheme": "light"}, {"screenshot_options": {"format": "jpeg"}}]
    assert not any([await _scrape(**v) for v in variants])
    assert all([await _scrape(**v) for v in variants])
    assert len(fetched) == 4
    assert not await _scrape(wait_for_selector="#late")
    assert not await _scrape(wait_for_selector="#late"), "a page whose wait failed must not be cached"


@pytest.mark.parametrize(
    ("pattern", "url", "expected"),
    [
        ("*/api/*", "https://a.test/api/items?x=1", True),
        ("*", "https://a.test/", True),
        ("https://a.test/api", "https://a.test/api", True),
        ("https://a.test/api", "https://a.test/api/2", False),
        ("*.json", "https://a.test/x.json?v=1", False),
        ("*/v?/x", "https://a.test/v1/x", False),
        ("*ab*b", "ab", False),
        ("*a*" * 200, "a" * 199, False),
    ],
)
def test_url_patterns(pattern, url, expected):
    assert url_matches(pattern, url) is expected


def test_bodies_are_decoded_by_type():
    assert decode_body(b'{"a": 1}', "application/problem+json; charset=utf-8", 100)["body"] == {"a": 1}
    broken = decode_body(b"{oops", "application/json", 100)
    assert (broken["body"], broken["encoding"]) == ("{oops", "text")
    assert decode_body("é".encode("latin-1"), "text/plain; charset=latin-1", 100)["body"] == "é"
    assert decode_body(b"abc", "text/plain; charset=nonsense", 100)["body"] == "abc"
    cut = decode_body(b'{"a": "' + b"x" * 50 + b'"}', "application/json", 10)
    assert (len(cut["body"]), cut["truncated"], cut["size"], cut["encoding"]) == (10, True, 59, "text")
    assert decode_body(b"+2AA- a-b", "text/plain; charset=utf-7", 100)["body"] == "+2AA- a-b", "a lone surrogate cannot be sent back"
    assert decode_body("привет".encode("cp1251"), "text/plain; charset=windows-1251", 100)["body"] == "привет"
    assert decode_body(b"\x89PNG", "image/png", 100)["encoding"] == "base64"
    assert decode_body(b"\x89PNG", "image/png", 2)["body"] is None


def test_a_slow_charset_does_not_stall_the_server():
    started = time.monotonic()
    decode_body(b"a-" + b"b9" * 40_000, "text/plain; charset=punycode", 100_000)
    assert time.monotonic() - started < 1


def test_deeply_nested_json_falls_back_to_text():
    out = decode_body(b"[" * 900 + b"]" * 900, "application/json", 10_000)
    assert out["encoding"] == "text"


class _Response:
    request = type("Q", (), {"method": "GET", "resource_type": "fetch"})
    status, headers = 302, {"location": "/next"}

    def __init__(self, url):
        self.url = url

    async def server_addr(self):
        return None


async def test_private_redirects_are_not_reported():
    recorder = ResponseRecorder(["*"])
    for url in ("http://127.0.0.1/hop", "http://1.1.1.1/hop"):
        recorder.on_response(_Response(url))
    found = await recorder.finish(5)
    assert [r["url"] for r in found] == ["http://1.1.1.1/hop"] and "error" not in found[0]


async def test_responses_not_checked_in_time_are_left_out(monkeypatch):
    async def _slow(host):
        await asyncio.sleep(5)

    monkeypatch.setattr("pawgrab.utils.url_safety._resolve", _slow)
    recorder = ResponseRecorder(["*"])
    for url in ("http://unknown.example/hop", "http://1.1.1.1/hop"):
        recorder.on_response(_Response(url))
    assert [r["url"] for r in await recorder.finish(0.2)] == ["http://1.1.1.1/hop"]


def test_credentials_are_redacted():
    out = redact_headers({"Authorization": "Bearer S", "set-cookie": "sid=S", "Cookie": "S", "x-api-key": "S", "proxy-authorization": "S", "accept": "text/html"})
    assert out.pop("accept") == "text/html"
    assert set(out.values()) == {"[redacted]"}


@pytest.mark.parametrize(("platform", "names"), [("windows", ("Android", "Linux armv81")), ("macos", ("iPhone", "iPhone"))])
def test_phone_identity_is_coherent(platform, names):
    for seed in range(1, 40):
        original = build_profile(seed, platform)
        emulation = Emulation(mobile=True)
        phone = emulation.identity(original)
        options = emulation.context_options(original, browser_type="chromium")
        assert names[0] in phone.user_agent and phone.platform == names[1]
        assert phone.vendor == original.vendor and phone.max_touch_points == 5
        assert options["screen"]["width"] == phone.viewport["width"] and options["screen"]["height"] > phone.viewport["height"]
        assert options["is_mobile"] and options["has_touch"]
        assert bool(emulation.client_hints(phone)) is (platform == "windows")
        assert emulation == Emulation.from_options(RenderOptions(mobile=True))
        assert phone == emulation.identity(original)
    assert "is_mobile" not in emulation.context_options(original, browser_type="firefox")


@pytest.mark.parametrize(
    ("url", "blocked"),
    [("https://securepubads.g.doubleclick.net/tag/js/gpt.js", True), ("https://notdoubleclick.net/x", False), ("https://example.com/doubleclick.net.js", False)],
)
async def test_ad_requests(url, blocked):
    class _Route:
        request = type("R", (), {"url": url})
        outcome = None

        async def abort(self):
            self.outcome = True

        async def fallback(self):
            self.outcome = False

    route = _Route()
    await block_ad_request(route)
    assert route.outcome is blocked
