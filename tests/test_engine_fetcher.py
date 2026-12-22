import time
from email.utils import formatdate
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import pawgrab.engine.fetcher as fetcher_mod
from pawgrab.engine.fetcher import (
    FetchResult,
    _backoff,
    _check_challenge,
    _decode_body,
    _fetch_with_browser,
    _is_browser_solvable,
    _parse_retry_after,
    _sanitize_headers,
    fetch_page,
    is_proxy_error,
)


def _make_result(html="<html>OK</html>", status=200, url="https://example.com", **fields):
    return FetchResult(html=html, status_code=status, url=url, **fields)


def _curl():
    return patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, return_value=_make_result())


def test_fetch_result_slots():
    r = _make_result()
    assert r.html == "<html>OK</html>"
    assert r.status_code == 200
    assert r.url == "https://example.com"
    assert r.used_browser is False
    assert r.challenge is None
    assert r.resp_headers == {}
    assert r.cookies == {}


def test_fetch_result_with_browser():
    r = FetchResult(html="", status_code=200, url="https://x.com", used_browser=True)
    assert r.used_browser is True


def test_check_challenge_clean():
    r = _make_result()
    c = _check_challenge(r)
    assert c.detected is False


def test_check_challenge_detected():
    r = _make_result(
        html='<script src="/cdn-cgi/challenge-platform/x/orchestrate/jsch/v1"></script>',
        status=403,
    )
    r.resp_headers = {"server": "cloudflare"}
    c = _check_challenge(r)
    assert c.detected is True


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"Host": "evil.com", "Accept": "text/html"}, {"Accept": "text/html"}),
        ({"Transfer-Encoding": "chunked", "X-Custom": "ok"}, {"X-Custom": "ok"}),
        ({"host": "evil.com", "HOST": "evil.com", "Content-Length": "0"}, {}),
        (None, None),
        ({}, {}),
        ({"Accept-Language": "en", "X-Custom": "value", "Cookie": "a=b"}, {"Accept-Language": "en", "X-Custom": "value", "Cookie": "a=b"}),
    ],
    ids=["host", "transfer_encoding", "case_insensitive", "none", "empty", "safe_headers"],
)
def test_sanitize_headers(headers, expected):
    assert _sanitize_headers(headers) == expected


async def test_fetch_page_uses_curl():
    with _curl():
        result = await fetch_page("https://example.com")
    assert result.html == "<html>OK</html>"
    assert result.used_browser is False


async def test_fetch_page_sanitizes_headers():
    with _curl() as curl:
        await fetch_page("https://example.com", headers={"Host": "evil.com", "Accept": "text/html"})
    passed_headers = curl.call_args.kwargs["headers"]
    assert "Host" not in passed_headers
    assert passed_headers["Accept"] == "text/html"


async def test_backoff_no_delay_first_attempt():
    start = time.monotonic()
    await _backoff(1)
    elapsed = time.monotonic() - start
    assert elapsed < 0.1


async def test_backoff_delays_on_retry():
    start = time.monotonic()
    await _backoff(2)
    elapsed = time.monotonic() - start
    assert elapsed >= 1.0


async def test_fetch_page_injects_referer():
    with _curl() as curl, patch("pawgrab.engine.fetcher.random_referer", return_value="https://www.google.com/"):
        await fetch_page("https://example.com")
    assert curl.call_args.kwargs["headers"]["Referer"] == "https://www.google.com/"


def test_fetch_result_stores_cookies():
    r = FetchResult(html="", status_code=200, url="https://x.com", cookies={"cf_clearance": "abc"})
    assert r.cookies == {"cf_clearance": "abc"}


def test_check_challenge_silent_block():
    r = FetchResult(html="Forbidden", status_code=403, url="https://x.com")
    c = _check_challenge(r)
    assert c.detected is True
    assert c.challenge_type == "silent_block"


def test_check_challenge_no_silent_block_on_normal_403():
    r = FetchResult(html="<html>" + "x" * 1000 + "</html>", status_code=403, url="https://x.com")
    c = _check_challenge(r)

    assert c.challenge_type != "silent_block"


def test_check_challenge_cf_mitigated_header():
    r = FetchResult(html="<html>OK</html>", status_code=200, url="https://x.com")
    r.resp_headers = {"cf-mitigated": "challenge"}
    c = _check_challenge(r)
    assert c.detected is True
    assert c.challenge_type == "cloudflare_mitigated"


@pytest.mark.parametrize(
    "status,headers,expected",
    [(429, {"Retry-After": "5"}, 5.0), (503, {"Retry-After": "7"}, 7.0), (200, {"Retry-After": "5"}, None), (429, {}, None)],
)
def test_parse_retry_after(status, headers, expected):
    assert _parse_retry_after(_make_result(status=status, resp_headers=headers)) == expected


@pytest.mark.parametrize(
    "message,expected",
    [
        ("net::ERR_PROXY_CONNECTION_FAILED", True),
        ("Connection refused by proxy", True),
        ("net::ERR_TUNNEL_CONNECTION_FAILED", True),
        ("Timeout 30000ms exceeded", False),
        ("Page crashed", False),
    ],
)
def test_is_proxy_error(message, expected):
    assert is_proxy_error(Exception(message)) is expected


class _FakeChallenge:
    def __init__(self, challenge_type):
        self.challenge_type = challenge_type


def test_is_browser_solvable_cloudflare_always():
    for t in ("cloudflare_js", "cloudflare_managed", "cloudflare_turnstile", "cloudflare_interstitial"):
        assert _is_browser_solvable(_FakeChallenge(t)) is True


def test_is_browser_solvable_none():
    assert _is_browser_solvable(None) is False
    assert _is_browser_solvable(_FakeChallenge(None)) is False


def test_captcha_types_need_solver_to_be_browser_solvable():
    with patch("pawgrab.engine.captcha_solver.get_solver") as gs:
        gs.return_value.available = False
        assert _is_browser_solvable(_FakeChallenge("recaptcha")) is False
        assert _is_browser_solvable(_FakeChallenge("datadome")) is False

    with patch("pawgrab.engine.captcha_solver.get_solver") as gs:
        gs.return_value.available = True
        assert _is_browser_solvable(_FakeChallenge("recaptcha")) is True
        assert _is_browser_solvable(_FakeChallenge("hcaptcha")) is True

        for t in ("datadome", "imperva", "aws_waf", "perimeterx", "akamai"):
            assert _is_browser_solvable(_FakeChallenge(t)) is True


async def test_cookies_use_isolated_page():
    page = AsyncMock(url="https://example.com")
    page.content = AsyncMock(return_value="<html><body>ok</body></html>")
    page.goto = AsyncMock(return_value=MagicMock(status=200, headers={}))
    page.context = MagicMock()
    page.context.add_cookies = AsyncMock()
    pool = MagicMock()
    pool.new_isolated_page = AsyncMock(return_value=page)
    pool.release_isolated_page = AsyncMock()

    pool.acquire = AsyncMock()
    pool.release = AsyncMock()
    with patch("pawgrab.engine.fetcher.detect_challenge") as det:
        det.return_value = MagicMock(detected=False)
        await _fetch_with_browser(
            "https://example.com",
            pool=pool,
            cookies={"session": "abc"},
            timeout=30000,
        )
    pool.new_isolated_page.assert_awaited_once()
    pool.release_isolated_page.assert_awaited_once()
    pool.acquire.assert_not_called()


def test_decode_body_detects_charset():
    text = "日本語のテキスト"
    body = text.encode("shift_jis")
    resp = MagicMock(encoding=None, content=body, text=body.decode("iso-8859-1"))
    assert text in _decode_body(resp, "text/html")


def test_decode_body_honors_meta_charset():
    html = '<html><head><meta charset="windows-1251"></head><body>Привет</body></html>'
    body = html.encode("windows-1251")
    resp = MagicMock(encoding="iso-8859-1", content=body, text=body.decode("iso-8859-1"))
    assert "Привет" in _decode_body(resp, "text/html")


def test_decode_body_trusts_explicit_charset():
    resp = MagicMock(encoding="utf-8", content=b"caf\xc3\xa9", text="café")
    assert _decode_body(resp, "text/html; charset=utf-8") == "café"


_BIG_OK = "<html>" + "x" * 600 + "</html>"


def test_parse_retry_after_http_date():
    r = FetchResult(html="", status_code=429, url="https://x.com")
    r.resp_headers = {"Retry-After": formatdate(time.time(), usegmt=True)}
    delay = _parse_retry_after(r)
    assert delay is not None and 0.0 <= delay <= 5.0


async def test_rate_limited_response_retried_until_success():
    r429 = _make_result(html=_BIG_OK, status=429)
    r200 = _make_result()
    with (
        patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, side_effect=[r429, r200]),
        patch.object(fetcher_mod.asyncio, "sleep", new_callable=AsyncMock),
        patch("pawgrab.engine.fetcher._warm_session", new_callable=AsyncMock, return_value={}),
    ):
        result = await fetch_page("https://example.com/page")
    assert result.status_code == 200


async def test_rate_limited_response_gives_up_after_budget():
    r429 = _make_result(html=_BIG_OK, status=429)
    with (
        patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, return_value=r429),
        patch.object(fetcher_mod.asyncio, "sleep", new_callable=AsyncMock) as mock_sleep,
        patch("pawgrab.engine.fetcher._warm_session", new_callable=AsyncMock, return_value={}),
    ):
        result = await fetch_page("https://example.com/page")
    assert result.status_code == 429
    assert mock_sleep.await_count == fetcher_mod._RATE_LIMIT_MAX_RETRIES


async def test_host_cooldown_penalize_and_reward():
    fetcher_mod._HOST_COOLDOWNS.clear()
    fetcher_mod._HOST_BLOCK_STREAKS.clear()
    try:
        await fetcher_mod._penalize_host("blocked.test")
        first = await fetcher_mod._host_cooldown_remaining("blocked.test")
        assert first > 0
        await fetcher_mod._penalize_host("blocked.test")
        second = await fetcher_mod._host_cooldown_remaining("blocked.test")
        assert second >= first
        await fetcher_mod._reward_host("blocked.test")
        assert await fetcher_mod._host_cooldown_remaining("blocked.test") == 0.0
    finally:
        fetcher_mod._HOST_COOLDOWNS.clear()
        fetcher_mod._HOST_BLOCK_STREAKS.clear()


async def test_challenge_response_penalizes_host():
    fetcher_mod._HOST_COOLDOWNS.clear()
    fetcher_mod._HOST_BLOCK_STREAKS.clear()
    blocked = FetchResult(
        html="<html>Just a moment...</html>",
        status_code=403,
        url="https://cf-blocked.example.com/x",
    )
    blocked.resp_headers = {"Server": "cloudflare"}
    try:
        with (
            patch("pawgrab.engine.fetcher._fetch_with_curl", new_callable=AsyncMock, return_value=blocked),
            patch("pawgrab.engine.fetcher._warm_session", new_callable=AsyncMock, return_value={}),
            patch("pawgrab.engine.fetcher._backoff", new_callable=AsyncMock),
        ):
            await fetch_page("https://cf-blocked.example.com/x")
        assert await fetcher_mod._host_cooldown_remaining("cf-blocked.example.com") > 0
    finally:
        fetcher_mod._HOST_COOLDOWNS.clear()
        fetcher_mod._HOST_BLOCK_STREAKS.clear()
