import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pawgrab.config import settings
from pawgrab.engine import fetcher
from pawgrab.engine.antibot import ChallengeDetection
from pawgrab.engine.browser import BrowserPool, _route_handler
from pawgrab.engine.detector import _cache, _run_heuristics, needs_js_rendering
from pawgrab.engine.fetcher import FetchResult, _check_challenge, _fetch_with_browser, fetch_page
from pawgrab.engine.scrape_service import build_response, scrape_url
from pawgrab.engine.sessions import cookies_for_url
from pawgrab.models.common import OutputFormat
from pawgrab.models.scrape import PageAction
from pawgrab.queue.manager import _FailFastRedis
from pawgrab.utils.url_safety import SSRFError, assert_public_peer, assert_public_url, shares_credentials, site_of
from tests.conftest import LocalHandler

PROSE = "<p>" + "The committee published its full findings on the river project today. " * 30 + "</p>"
MD = [OutputFormat.MARKDOWN]


class _Handler(LocalHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        self.server.seen.append((self.path, dict(self.headers)))
        port = self.server.server_port
        status, kind, headers, body = 200, "text/html; charset=utf-8", {}, f"<html><body>{PROSE}</body></html>".encode()
        match self.path:
            case "/login":
                headers["Set-Cookie"] = "sid=SECRET; Path=/"
            case "/offsite":
                status, headers["Location"] = 302, f"http://localhost:{port}/landed"
            case "/hop":
                status, headers["Location"], headers["Set-Cookie"] = 302, "/after", "gate=1; Path=/"
            case "/file":
                status, headers["Location"] = 302, "file:///etc/hostname"
            case "/":
                headers["Set-Cookie"] = "anon=1; Path=/"
            case "/loop":
                status, headers["Location"] = 302, "/loop"
            case "/refresh":
                body = b"<html><head><meta http-equiv='refresh' content='0; url=/after'></head><body>Moved</body></html>"
            case "/sjis":
                kind = "text/html"
                body = ("<html><head><meta charset='shift_jis'></head><body>" + "日本語の文章です。" * 50 + "</body></html>").encode("shift_jis")
            case "/audio":
                kind, body = "audio/mpeg", b"ID3\x04\x00\x00\x00"
            case "/limited":
                status, headers["Retry-After"] = 429, "3600"
                body = b"<html><body>" + b"slow down " * 60 + b"</body></html>"
            case "/drop" if sum(p == "/drop" for p, _ in self.server.seen) == 1:
                self.close_connection = True
                return
            case "/slow":
                time.sleep(3)
        self.reply(body, status, kind, **headers)


@pytest.fixture
def site(serve, monkeypatch):
    server = serve(_Handler, "0.0.0.0")
    server.handle_error = lambda *a: None
    monkeypatch.setattr(settings, "session_warming", False)
    monkeypatch.setattr(settings, "respect_robots", False)
    server.headers_for = lambda path: [h for p, h in server.seen if p == path][-1]
    return server


@pytest.fixture(autouse=True)
async def _fresh_sessions():
    fetcher._HOST_COOLDOWNS.clear()
    fetcher._HOST_BLOCK_STREAKS.clear()
    fetcher._sessions.clear()
    yield
    await fetcher.close_sessions()


async def test_login_cookie_is_not_replayed_for_other_callers(site):
    await fetch_page(f"{site.base}/login", headers={"Authorization": "Bearer A"})
    await fetch_page(f"{site.base}/page")
    assert "Cookie" not in site.headers_for("/page")


async def test_credentials_do_not_follow_a_redirect_to_another_host(site):
    await fetch_page(f"{site.base}/offsite", headers={"Authorization": "Bearer A", "X-Trace": "1"}, cookies={"k": "v"})
    landed = site.headers_for("/landed")
    assert "Authorization" not in landed and "Cookie" not in landed
    assert landed["X-Trace"] == "1"
    assert site.headers_for("/offsite")["Cookie"] == "k=v"


async def test_cookies_set_while_redirecting_are_sent_and_returned(site):
    result = await fetch_page(f"{site.base}/hop", cookies={"k": "v"})
    assert sorted(site.headers_for("/after")["Cookie"].split("; ")) == ["gate=1", "k=v"]
    assert result.cookies == {"gate": "1"}


async def test_redirect_loop_is_an_error(site):
    with pytest.raises(Exception, match="redirects"):
        await fetch_page(f"{site.base}/loop")


async def test_immediate_meta_refresh_is_followed(site):
    result = await fetch_page(f"{site.base}/refresh")
    assert result.url.endswith("/after") and "river project" in result.html


async def test_meta_charset_used_when_header_names_none(site):
    assert "日本語" in (await fetch_page(f"{site.base}/sjis")).html


async def test_binary_body_is_rejected_instead_of_decoded(site):
    with pytest.raises(ValueError, match="audio/mpeg"):
        await fetch_page(f"{site.base}/audio")


async def test_dropped_connection_is_retried_once(site):
    assert (await fetch_page(f"{site.base}/drop")).status_code == 200


async def test_long_retry_after_returns_429_instead_of_timing_out(site):
    t0 = time.monotonic()
    resp = await scrape_url(f"{site.base}/limited", formats=MD, timeout=5000)
    assert time.monotonic() - t0 < 2
    assert not resp.success and "429" in resp.error and resp.metadata.status_code == 429


async def test_scrape_api_answers_504_on_timeout(client, site):
    with patch("pawgrab.api.scrape.try_browser_pool", new_callable=AsyncMock, return_value=None):
        resp = await client.post("/scrape", json={"url": f"{site.base}/slow", "timeout": 1000})
    assert resp.status_code == 504 and resp.json()["code"] == "timeout"


async def test_guard_wait_counts_against_the_timeout():
    async def stuck(url):
        await asyncio.sleep(30)

    with patch("pawgrab.engine.scrape_service.guard_url", stuck), pytest.raises(TimeoutError):
        await scrape_url("https://example.com/", timeout=200)


async def test_line_breaks_cannot_smuggle_headers(site):
    await fetch_page(f"{site.base}/page", headers={"X-A": "1\r\nX-Smuggled: y", "X-B": "ok"})
    sent = site.headers_for("/page")
    assert "X-Smuggled" not in sent and sent["X-B"] == "ok"


async def test_redirect_to_a_local_file_is_refused(site):
    with pytest.raises(SSRFError):
        await fetch_page(f"{site.base}/file")


async def test_shared_warm_up_cookies_are_not_sent_with_a_login(site, monkeypatch):
    """A site can tie the login to the session id it is shown, which other callers share."""
    monkeypatch.setattr(settings, "session_warming", True)
    fetcher._WARMED_HOSTS.clear()
    await fetch_page(f"{site.base}/page")
    assert site.headers_for("/page")["Cookie"] == "anon=1"
    await fetch_page(f"{site.base}/account", cookies={"remember": "me"})
    assert site.headers_for("/account")["Cookie"] == "remember=me"


async def test_host_blocked_a_thousand_times_can_still_be_fetched():
    for _ in range(1100):
        await fetcher._penalize_host("blocked.example")
    assert await fetcher._host_cooldown_remaining("blocked.example") <= fetcher._COOLDOWN_CAP_S


def _page(body, status=200, **kw):
    return FetchResult(f"<html><head><title>T</title></head><body>{body}</body></html>", status, "https://a.com/x", **kw)


def _build(result, **kw):
    return build_response(result, formats=MD, include_metadata=True, **kw)


def test_challenge_page_is_a_failure_without_its_text():
    challenge = ChallengeDetection(detected=True, challenge_type="cloudflare_interstitial", detail="Detected")
    resp = _build(_page("<p>Checking your browser</p>", 403, challenge=challenge))
    assert not resp.success and "cloudflare_interstitial" in resp.error
    assert resp.markdown is None and resp.metadata.status_code == 403


def test_error_page_with_text_stays_a_result():
    resp = _build(_page("<p>We could not find that page, try the archive.</p>", 404))
    assert resp.success and "archive" in resp.markdown
    assert any("404" in w for w in resp.warnings)


def test_full_article_behind_a_challenge_marker_is_kept():
    challenge = ChallengeDetection(detected=True, challenge_type="akamai", detail="Detected")
    assert _build(_page(PROSE, 403, challenge=challenge)).success


def test_server_error_stub_is_a_failure():
    resp = _build(_page("<h1>502 Bad Gateway</h1><p>nginx</p>", 502))
    assert not resp.success and "502" in resp.error


@pytest.mark.parametrize(
    "extra",
    [
        "<script src='https://www.google.com/recaptcha/api.js'></script>",
        "<meta http-equiv='refresh' content='900;url=/'>",
        "<link href='https://d1.cloudfront.net/a.css'><p>error budgets</p>",
    ],
)
def test_ordinary_page_is_not_a_challenge(extra):
    """These cost up to three retries with backoff on a page that was already in hand."""
    assert not _check_challenge(_page(extra + PROSE)).detected


def test_404_media_title_is_not_an_error_page():
    assert not _check_challenge(FetchResult(f"<html><title>404 Media</title><body>{PROSE}</body></html>", 200, "https://a.com")).detected


def _rendered():
    head = "<html lang='en'><head><title>Real title</title><meta name='description' content='Desc'></head>"
    html = f"{head}<body><article>{PROSE}<b class='price'>42 euros</b></article><footer>Footer text</footer></body></html>"
    return FetchResult(html, 200, "https://a.com/x", used_browser=True, readability_html=f"<div>{PROSE}<b>42 euros</b></div>")


def test_rendered_page_keeps_metadata():
    meta = _build(_rendered()).metadata
    assert (meta.title, meta.description, meta.language) == ("Real title", "Desc", "en")


def test_rendered_page_honours_selector_and_whole_page():
    assert _build(_rendered(), css_selector=".price").markdown.strip(" *\n") == "42 euros"
    assert "Footer text" in _build(_rendered(), only_main_content=False).markdown


def test_rendered_article_is_not_reduced_to_a_part_of_itself(monkeypatch):
    monkeypatch.setattr("pawgrab.engine.cleaner._trafilatura_html", lambda *_args, **_kwargs: "")

    def section(name, *subsections, size=8):
        ending = "which none of the other paragraphs says, not even in part, and it goes on for a few more words, commas, and clauses."
        text = "".join(f"<p>{name} paragraph {i} says {i + 9} things about {name}, {ending}</p>" for i in range(size))
        return f"<section><h2>{name}</h2>{''.join(f'<section><h3>{title}</h3>{text}</section>' for title in subsections) or text}</section>"

    parts = [section(name, "First", "Second", "Third") for name in ("History", "Methods", "Tools", "Limits")]
    body = f"<div><div>{''.join(parts)}{section('Law', size=12)}</div></div>"
    result = FetchResult(f"<html><head><title>T</title></head><body><main>{body}</main></body></html>", 200, "https://a.com/x", used_browser=True, readability_html=body)
    markdown = _build(result).markdown
    assert all(f"{name} paragraph 7" in markdown for name in ("History", "Methods", "Tools", "Limits", "Law"))


def _browser_mocks():
    page = AsyncMock()
    page.url = "https://example.com"
    page.content = AsyncMock(return_value="<html><body>ok</body></html>")
    page.goto = AsyncMock(return_value=MagicMock(status=200, headers={}))
    page.context = MagicMock()
    page.context.add_cookies = AsyncMock()
    page.on = MagicMock()
    pool = MagicMock(spec=["acquire", "release", "new_isolated_page", "release_isolated_page"])
    for name in ("acquire", "new_isolated_page"):
        setattr(pool, name, AsyncMock(return_value=page))
    pool.release = AsyncMock()
    pool.release_isolated_page = AsyncMock()
    return page, pool


@pytest.mark.parametrize(
    "option", [{"headers": {"Authorization": "Bearer A"}}, {"geolocation": {"latitude": 1.0, "longitude": 2.0}}, {"actions": [PageAction(type="wait", amount=1)]}]
)
async def test_personal_browser_options_never_touch_a_pooled_page(option):
    page, pool = _browser_mocks()
    await _fetch_with_browser("https://example.com", pool=pool, timeout=1000, **option)
    pool.acquire.assert_not_called()
    pool.new_isolated_page.assert_awaited_once()
    page.set_extra_http_headers.assert_not_called()


async def test_browser_sends_a_cookie_header_through_the_jar():
    page, pool = _browser_mocks()
    await _fetch_with_browser("https://example.com", pool=pool, timeout=1000, headers={"Cookie": "a=1; b=x=y"})
    filed = {(c["url"], c["name"], c["value"]) for c in page.context.add_cookies.await_args.args[0]}
    assert filed == {(u, *c) for u in ("https://example.com", "https://www.example.com") for c in (("a", "1"), ("b", "x=y"))}


async def test_credentials_are_withheld_when_the_browser_cannot_scope_them():
    page, pool = _browser_mocks()
    page.context.new_cdp_session = AsyncMock(side_effect=RuntimeError("Chromium only"))
    result = await _fetch_with_browser("https://example.com", pool=pool, timeout=1000, headers={"Authorization": "Bearer A"})
    page.set_extra_http_headers.assert_not_called()
    page.route.assert_not_called()
    assert "Authorization" in result.action_warnings[0] and "Bearer A" not in result.action_warnings[0]


async def test_browser_page_with_a_private_frame_is_refused():
    """Redirect hops skip the request guard, and a screenshot would show the frame."""
    page, pool = _browser_mocks()
    page.frames = [MagicMock(url="https://example.com"), MagicMock(url="http://169.254.169.254/latest/meta-data/")]
    with pytest.raises(SSRFError):
        await _fetch_with_browser("https://example.com", pool=pool, timeout=1000, capture_screenshot=True)
    page.screenshot.assert_not_called()


async def test_browser_honours_a_short_timeout():
    page, pool = _browser_mocks()
    await _fetch_with_browser("https://example.com", pool=pool, timeout=4000)
    assert 3000 < page.goto.await_args.kwargs["timeout"] <= 4000


async def test_browser_page_ending_on_private_address_is_refused():
    page, pool = _browser_mocks()
    page.url = "http://169.254.169.254/latest/meta-data/"
    with pytest.raises(SSRFError):
        await _fetch_with_browser("https://example.com", pool=pool, timeout=1000)
    pool.release.assert_awaited_once()


async def test_browser_blocks_script_navigation_to_private_address():
    route = AsyncMock()
    route.request = MagicMock(url="http://127.0.0.1:6379/", resource_type="document")
    await _route_handler(route)
    route.abort.assert_awaited_once()
    route.continue_.assert_not_called()


async def test_failed_render_keeps_the_fetched_page():
    shell = _page("<div id='root'></div><p>Short but real text.</p>")
    with (
        patch("pawgrab.engine.fetcher._fetch_with_curl", AsyncMock(return_value=shell)),
        patch("pawgrab.engine.fetcher._fetch_with_browser", AsyncMock(side_effect=RuntimeError("crashed"))),
    ):
        assert await fetch_page("https://example.com/", browser_pool=object()) is shell


async def test_failed_browser_start_is_reported_at_once():
    pool = BrowserPool(pool_size=1)
    with pytest.raises(RuntimeError):
        await pool.start()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="failed to start"):
        await pool.acquire(timeout=5)
    assert time.monotonic() - t0 < 1


@pytest.mark.parametrize("url", ["http://100.100.100.200/", "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::7f00:1]/"])
async def test_disguised_private_addresses_are_blocked(url):
    with pytest.raises(SSRFError):
        await assert_public_url(url)


def test_peer_check_catches_dns_rebinding(monkeypatch):
    monkeypatch.setattr("pawgrab.utils.url_safety.getproxies", dict)
    with pytest.raises(SSRFError):
        assert_public_peer("10.0.0.5", "http://rebind.example.com/")
    assert_public_peer("93.184.216.34", "http://example.com/")
    monkeypatch.setattr("pawgrab.utils.url_safety.getproxies", lambda: {"http": "http://127.0.0.1:3128"})
    assert_public_peer("127.0.0.1", "http://example.com/")


@pytest.mark.parametrize(
    "origin,target,expected",
    [
        ("https://example.com/a", "https://www.example.com/b", True),
        ("http://example.com/", "https://example.com/", True),
        ("https://example.com/", "http://example.com/", False),
        ("https://example.com/", "https://example.com:8443/", False),
        ("https://example.com/", "https://evil.com/", False),
    ],
)
def test_shares_credentials(origin, target, expected):
    assert shares_credentials(origin, target) is expected


def test_site_of_knows_common_second_level_domains():
    assert site_of("news.bbc.co.uk") == "bbc.co.uk"
    assert site_of("a.example.com") == "example.com"
    assert site_of("10.0.0.1") == "10.0.0.1"


async def test_stuck_dns_does_not_hang(monkeypatch):
    monkeypatch.setattr("pawgrab.utils.url_safety._DNS_TIMEOUT_S", 0.1)
    monkeypatch.setattr("pawgrab.utils.url_safety.socket.getaddrinfo", lambda *a, **k: time.sleep(1))
    t0 = time.monotonic()
    await assert_public_url("http://example.com/")
    assert time.monotonic() - t0 < 0.8


async def test_iframe_on_private_host_is_not_fetched():
    shell = _page("<iframe src='https://internal.a.com/doc'></iframe>")
    fetched = []

    async def fake_fetch(url, **kwargs):
        fetched.append(url)
        return shell

    async def guard(url):
        if "internal" in url:
            raise SSRFError(url)

    with patch("pawgrab.engine.scrape_service.fetch_page", fake_fetch), patch("pawgrab.engine.scrape_service.guard_url", guard):
        await scrape_url("https://a.com/x", formats=MD)
    assert fetched == ["https://a.com/x"]


async def _scrape_twice(monkeypatch, first: dict, second: dict):
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append(kwargs)
        return _page(f"<p>Account page number {len(calls)}</p>" + PROSE)

    monkeypatch.setattr("pawgrab.engine.scrape_service.fetch_page", fake_fetch)
    monkeypatch.setattr("pawgrab.engine.scrape_service.guard_url", AsyncMock())
    a = await scrape_url("https://a.com/me", formats=MD, cache_ttl=60, **first)
    b = await scrape_url("https://a.com/me", formats=MD, cache_ttl=60, **second)
    return a, b, len(calls)


@pytest.mark.parametrize(
    "first,second",
    [
        ({"cookies": {"sid": "alice"}}, {}),
        ({"headers": {"Authorization": "Bearer alice"}}, {"headers": {"Authorization": "Bearer bob"}}),
        ({"headers": {"X-Api-Key": "alice"}}, {}),
        ({}, {"citations": True}),
        ({}, {"word_count_threshold": 5}),
        ({}, {"extract_media": True}),
        ({}, {"include_metadata": False}),
        ({}, {"headers": {"Accept-Language": "de"}}),
        ({}, {"monitor": True}),
        ({}, {"geolocation": {"latitude": 1.0, "longitude": 2.0}}),
    ],
)
async def test_cache_never_crosses_requests(fake_redis, monkeypatch, first, second):
    _, b, calls = await _scrape_twice(monkeypatch, first, second)
    assert calls == 2 and not b.cache_hit


async def test_cache_serves_identical_requests(fake_redis, monkeypatch):
    a, b, calls = await _scrape_twice(monkeypatch, {}, {})
    assert calls == 1 and b.cache_hit and b.markdown == a.markdown


async def test_personal_pages_stay_out_of_the_shared_index(fake_redis, monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr("pawgrab.engine.index.upsert", upsert)
    await _scrape_twice(monkeypatch, {"cookies": {"sid": "alice"}}, {"headers": {"Authorization": "x"}})
    upsert.assert_not_called()


async def test_empty_response_does_not_poison_the_render_decision():
    _cache.clear()
    assert needs_js_rendering("", url="https://a.com/poison")
    assert not needs_js_rendering(f"<html><body>{PROSE}</body></html>", url="https://a.com/poison")


def test_server_rendered_framework_page_needs_no_browser():
    assert not _run_heuristics(f"<html><body><div id='__next'>{PROSE}</div><script id='__NEXT_DATA__'>{{}}</script></body></html>")


async def test_session_cookies_only_return_to_their_site():
    session = {"own_cookies": {"mine": "1"}, "site_cookies": {"bank.com": {"sid": "s"}}}
    assert cookies_for_url(session, "https://www.bank.com/x") == {"mine": "1", "sid": "s"}
    assert cookies_for_url(session, "https://evil.com/") == {"mine": "1"}


async def test_redis_outage_is_remembered_briefly():
    from redis.exceptions import ConnectionError as RedisConnectionError

    redis = _FailFastRedis.from_url("redis://127.0.0.1:1/0")
    with pytest.raises(RedisConnectionError):
        await redis.get("a")
    with pytest.raises(RedisConnectionError, match="recent connection failure"):
        await redis.get("a")


@pytest.mark.parametrize("path,body", [("/crawl", {"url": "https://a.com"}), ("/batch/scrape", {"urls": ["https://a.com"]})])
async def test_job_endpoints_answer_503_quickly_without_redis(client, path, body):
    t0 = time.monotonic()
    resp = await client.post(path, json=body)
    assert resp.status_code == 503 and resp.json()["code"] == "queue_unavailable"
    assert time.monotonic() - t0 < 2


async def test_cookies_for_an_https_page_never_travel_over_http():
    session = fetcher.AsyncSession()
    fetcher._seed_cookies(session, "https://shop.test/", {"sid": "S"})
    fetcher._seed_cookies(session, "http://plain.test/", {"sid": "S"})
    assert {c.domain: c.secure for c in session.cookies.jar} == {"shop.test": True, "www.shop.test": True, "plain.test": False, "www.plain.test": False}
    await session.close()
