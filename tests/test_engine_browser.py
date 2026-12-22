import asyncio
import re
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import pawgrab.engine.browser as browser_mod
from pawgrab.config import settings
from pawgrab.engine.browser import (
    _HARMFUL_DEFAULT_ARGS,
    _STEALTH_CHROMIUM_ARGS,
    BrowserPool,
    _build_evasion_script,
    _detect_cloudflare,
    _redact_endpoint,
    _strip_section,
)
from pawgrab.engine.fingerprint import build_profile
from pawgrab.engine.geoip import ProxyGeo


@pytest.mark.parametrize(
    "browser_type,snippets",
    [
        pytest.param("chromium", ["UNMASKED_VENDOR_WEBGL", "UNMASKED_RENDERER_WEBGL", "Apple Inc."], id="contains_webgl_spoof"),
        pytest.param("chromium", ["Apple Computer, Inc.", "navigator", "vendor", "deviceMemory", "hardwareConcurrency", "maxTouchPoints"], id="contains_navigator_spoofs"),
        pytest.param("firefox", ["getImageData", "noiseR"], id="contains_canvas_noise_firefox"),
        pytest.param("chromium", ["window.chrome", "webdriver"], id="removes_chrome_markers"),
        pytest.param("chromium", ["plugins", "PDF Viewer", "mimeTypes"], id="has_plugins_spoof"),
        pytest.param("firefox", ["RTCPeerConnection", "iceServers"], id="has_webrtc_block_firefox"),
        pytest.param("chromium", ["AudioContext", "getFloatFrequencyData"], id="has_audio_context_spoof"),
        pytest.param("chromium", ["getBattery"], id="removes_battery_api"),
        pytest.param("chromium", ["bluetooth"], id="removes_bluetooth"),
        pytest.param("chromium", ["speechSynthesis"], id="has_speech_synthesis"),
        pytest.param("firefox", ["noiseR", "noiseG", "noiseB"], id="canvas_noise_multi_channel"),
        pytest.param("firefox", ["toDataURL", "putImageData"], id="has_todataurl_noise"),
    ],
)
def test_evasion_script_contains(browser_type, snippets):
    script = _build_evasion_script(browser_type=browser_type)
    assert [s for s in snippets if s not in script] == []


def test_build_evasion_script_strips_canvas_noise_chromium():
    script = _build_evasion_script(browser_type="chromium")
    assert "noiseR" not in script


def test_build_evasion_script_uses_valid_renderer():
    profile = build_profile()
    script = _build_evasion_script(profile=profile)
    assert profile.webgl_renderer in script


def test_build_evasion_script_matches_platform_identity():
    mac = build_profile(platform="macos")
    mac_script = _build_evasion_script(profile=mac)
    assert "MacIntel" in mac_script
    assert "Apple Computer, Inc." in mac_script

    assert "delete window.chrome" in mac_script
    win = build_profile(platform="windows")
    win_script = _build_evasion_script(profile=win)
    assert "Win32" in win_script
    assert "Google Inc." in win_script
    assert win.webgl_renderer in win_script

    assert "delete window.chrome" not in win_script
    assert "Samantha" not in win_script


def test_build_evasion_script_varies():
    scripts = {_build_evasion_script() for _ in range(20)}
    assert len(scripts) > 1


def test_build_evasion_script_strips_webrtc_chromium():
    script = _build_evasion_script(browser_type="chromium")
    assert "iceServers" not in script


def test_stealth_chromium_args_populated():
    assert len(_STEALTH_CHROMIUM_ARGS) >= 80
    assert "--disable-blink-features=AutomationControlled" in _STEALTH_CHROMIUM_ARGS


def test_harmful_default_args_populated():
    assert "--enable-automation" in _HARMFUL_DEFAULT_ARGS
    assert len(_HARMFUL_DEFAULT_ARGS) == 5


@pytest.mark.parametrize(
    "argument",
    [
        "--fingerprinting-canvas-image-data-noise",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--force-webrtc-ip-handling-policy",
        "--enable-async-dns",
        "--enable-tcp-fast-open",
        "--disable-cookie-encryption",
    ],
)
def test_stealth_args_include(argument):
    assert argument in _STEALTH_CHROMIUM_ARGS


@pytest.mark.parametrize("feature", ["TrustTokens", "IsolateOrigins", "site-per-process"])
def test_stealth_args_mention_feature(feature):
    assert feature in " ".join(_STEALTH_CHROMIUM_ARGS)


def test_strip_section_removes_tagged_content():
    text = "before\n// __BEGIN_FOO__\nremoved\n// __END_FOO__\nafter"
    result = _strip_section(text, "FOO")
    assert "removed" not in result
    assert "before" in result
    assert "after" in result


def test_strip_section_no_match():
    text = "unchanged text"
    assert _strip_section(text, "BAR") == text


@pytest.mark.parametrize(
    "html,kind",
    [
        ("<html><script>cType: 'non-interactive'</script></html>", "non-interactive"),
        ('<html><script>cType: "managed"</script></html>', "managed"),
        ("<html><script>cType: 'interactive'</script></html>", "interactive"),
        ('<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>', "embedded_turnstile"),
    ],
)
def test_detect_cloudflare(html, kind):
    assert _detect_cloudflare(html) == kind


def test_detect_cloudflare_none():
    assert _detect_cloudflare("<html>Normal page</html>") is None
    assert _detect_cloudflare("") is None
    assert _detect_cloudflare(None) is None


def test_evasion_script_honors_profile():
    profile = build_profile(42069)
    script = _build_evasion_script(profile=profile)
    assert profile.webgl_renderer in script
    assert str(profile.hardware_concurrency) in script
    assert str(profile.device_memory) in script


def test_context_kwargs_uses_profile():
    pool = BrowserPool()
    profile = build_profile(42069)
    kw = pool._context_kwargs(profile=profile)
    assert kw["user_agent"] == profile.user_agent
    assert kw["timezone_id"] == profile.timezone
    assert kw["locale"] == profile.locale
    assert kw["viewport"] == profile.viewport


def test_context_kwargs_geo_overrides_profile():
    pool = BrowserPool()
    profile = build_profile(42069)
    geo = ProxyGeo(
        ip="1.2.3.4",
        timezone="Asia/Tokyo",
        locale="en-US",
        accept_language="en-US,en;q=0.9,ja;q=0.7",
        latitude=35.6,
        longitude=139.7,
        country="JP",
    )
    kw = pool._context_kwargs(proxy_url="http://p:8080", profile=profile, geo=geo)

    assert kw["timezone_id"] == "Asia/Tokyo"
    assert kw["extra_http_headers"]["Accept-Language"] == geo.accept_language

    assert kw["geolocation"]["latitude"] == 35.6
    assert kw["proxy"] == {"server": "http://p:8080"}


async def test_acquire_self_heals_on_timeout(monkeypatch):
    """A starved pool queue mints a page instead of hanging forever."""

    pool = BrowserPool()
    sentinel = object()
    pool._mint_page = AsyncMock(return_value=sentinel)

    page = await pool.acquire(timeout=0.05)
    assert page is sentinel
    pool._mint_page.assert_awaited_once()


async def test_release_isolated_page_closes_context():
    pool = BrowserPool()
    page = MagicMock()
    page.context = MagicMock()
    page.context.close = AsyncMock()
    await pool.release_isolated_page(page)
    page.context.close.assert_awaited_once()


async def test_interrupted_page_setup_closes_its_context(monkeypatch):
    """A render cancelled at its deadline used to leave the new context open for good."""

    monkeypatch.setattr(settings, "stealth_mode", False)
    ctx = MagicMock(route=AsyncMock(), close=AsyncMock(), new_page=AsyncMock(side_effect=asyncio.CancelledError))
    pool = BrowserPool()
    pool._ensure_proxy_browser = AsyncMock(return_value=MagicMock(new_context=AsyncMock(return_value=ctx)))
    with pytest.raises(asyncio.CancelledError):
        await pool.new_isolated_page()
    ctx.close.assert_awaited_once()


async def test_proxy_browser_is_launched_once_and_replaced_after_a_crash(monkeypatch):
    browsers = []

    async def launch(**kwargs):
        await asyncio.sleep(0)
        browsers.append(MagicMock(is_connected=MagicMock(return_value=True)))
        return browsers[-1]

    pool = BrowserPool()
    pool._cdp_url = ""
    pool._playwright = MagicMock()
    pool._playwright.chromium.launch = launch
    await asyncio.gather(*(pool._ensure_proxy_browser() for _ in range(3)))
    assert len(browsers) == 1
    browsers[0].is_connected.return_value = False
    assert await pool._ensure_proxy_browser() is browsers[1]


async def test_recycling_leaves_cookies_of_pages_in_use():
    pool = BrowserPool(pool_size=2)
    pool._persistent_ctx = MagicMock(clear_cookies=AsyncMock())
    page = MagicMock(context=pool._persistent_ctx, url="https://www.a.com/x", evaluate=AsyncMock(), goto=AsyncMock())
    await pool.release(page)
    pattern = pool._persistent_ctx.clear_cookies.await_args.kwargs["domain"]
    assert pattern.search(".a.com") and not pattern.search("b.com")
    await pool.release(page)
    assert pool._persistent_ctx.clear_cookies.await_args.kwargs == {}


async def test_acquire_skips_pages_that_crashed_while_idle():
    pool = BrowserPool(pool_size=1)
    pool._mint_page = AsyncMock(return_value="fresh")
    await pool._pages.put(MagicMock(is_closed=MagicMock(return_value=True)))
    assert await pool.acquire(timeout=0.05) == "fresh"


async def test_session_profile_is_rebuilt_when_its_browser_died():
    pool = BrowserPool()
    dead = MagicMock(new_page=AsyncMock(side_effect=RuntimeError("closed")), close=AsyncMock())
    live = MagicMock(new_page=AsyncMock(return_value="page"))
    pool._session_contexts["s"] = dead
    pool._session_context = AsyncMock(side_effect=[dead, live])
    assert await pool.acquire_session_page("s") == "page"
    dead.close.assert_awaited_once()


def test_proxy_credentials_are_passed_separately():
    """Playwright drops credentials from the server URL, so such proxies answered 407."""

    kw = BrowserPool()._context_kwargs(proxy_url="http://user:p%40ss@proxy.example:8080")
    assert kw["proxy"] == {"server": "http://proxy.example:8080", "username": "user", "password": "p@ss"}


def test_evasion_script_chrome_identity_has_client_hints():
    win = build_profile(seed=7, platform="windows")
    script = _build_evasion_script(browser_type="chromium", profile=win)
    assert "getHighEntropyValues" in script
    assert 'brand: "Google Chrome"' in script

    assert not [t for t in re.split(r"__", script) if t.isupper() and t not in ("BEGIN_CHROME_ONLY", "END_CHROME_ONLY")]


def test_evasion_script_safari_identity_drops_user_agent_data():
    mac = build_profile(seed=7, platform="macos")
    script = _build_evasion_script(browser_type="chromium", profile=mac)
    assert "delete navigator.userAgentData" in script
    assert "getHighEntropyValues" not in script


def test_evasion_script_geometry_and_notification():
    script = _build_evasion_script()
    assert "outerHeight" in script
    assert "availHeight" in script
    assert "Notification, 'permission'" in script.replace("Object.defineProperty(Notification, 'permission'", "Notification, 'permission'")
    assert "requestAdapterInfo" in script


def test_context_kwargs_windows_gets_sec_ch_ua_headers():
    pool = BrowserPool()
    profile = build_profile(seed=7, platform="windows")
    kwargs = pool._context_kwargs(profile=profile)
    extra = kwargs["extra_http_headers"]
    assert "sec-ch-ua" in extra
    assert "Windows" in extra["sec-ch-ua-platform"]
    assert kwargs["permissions"] == ["geolocation"]


def test_context_kwargs_safari_no_client_hint_headers():
    pool = BrowserPool()
    profile = build_profile(seed=7, platform="macos")
    kwargs = pool._context_kwargs(profile=profile)
    extra = kwargs["extra_http_headers"]
    assert "sec-ch-ua" not in extra


def test_redact_endpoint_drops_path_and_query():
    assert _redact_endpoint("ws://cloak.host:9222/devtools/browser?token=secret") == "ws://cloak.host:9222"
    assert _redact_endpoint("not a url") == "<endpoint>"


def test_cdp_property_chromium_only(monkeypatch):
    monkeypatch.setattr(settings, "browser_cdp_url", "ws://localhost:9222")
    assert BrowserPool()._cdp is True
    assert BrowserPool(browser_type="firefox")._cdp is False
    monkeypatch.setattr(settings, "browser_cdp_url", "")
    assert BrowserPool()._cdp is False


def test_cdp_url_whitespace_stripped(monkeypatch):
    monkeypatch.setattr(settings, "browser_cdp_url", "  ws://localhost:9222  ")
    assert BrowserPool()._cdp_url == "ws://localhost:9222"


def _fake_cdp_playwright(monkeypatch):
    """Patch async_playwright so start() connects to a mock CDP browser."""

    ctx = MagicMock()
    ctx.new_page = AsyncMock(side_effect=lambda: MagicMock())
    ctx.add_init_script = AsyncMock()
    ctx.route = AsyncMock()
    ctx.grant_permissions = AsyncMock()
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=ctx)
    browser.close = AsyncMock()
    chromium = MagicMock()
    chromium.connect_over_cdp = AsyncMock(return_value=browser)
    chromium.launch_persistent_context = AsyncMock(side_effect=AssertionError("should not launch"))
    chromium.launch = AsyncMock(side_effect=AssertionError("should not launch"))
    pw = MagicMock()
    pw.chromium = chromium
    pw.stop = AsyncMock()
    starter = MagicMock()
    starter.start = AsyncMock(return_value=pw)
    monkeypatch.setattr(browser_mod, "async_playwright", lambda: starter)
    return browser, ctx, chromium


async def test_start_connects_over_cdp(monkeypatch):
    monkeypatch.setattr(settings, "browser_cdp_url", "ws://cloak:9222/dt?token=x")
    monkeypatch.setattr(settings, "stealth_mode", False)
    browser, ctx, chromium = _fake_cdp_playwright(monkeypatch)

    pool = BrowserPool(pool_size=2)
    await pool.start()

    chromium.connect_over_cdp.assert_awaited_once()
    assert chromium.connect_over_cdp.await_args.args[0] == "ws://cloak:9222/dt?token=x"
    assert chromium.connect_over_cdp.await_args.kwargs["timeout"] == settings.browser_cdp_timeout_ms
    chromium.launch_persistent_context.assert_not_called()
    assert pool._browser is browser
    assert pool._persistent_ctx is ctx
    assert pool._user_data_dir is None
    assert pool._pages.qsize() == 2

    await pool.stop()
    browser.close.assert_awaited_once()


async def test_cdp_ensure_proxy_browser_reuses_connection(monkeypatch):
    monkeypatch.setattr(settings, "browser_cdp_url", "ws://cloak:9222")
    browser, _ctx, chromium = _fake_cdp_playwright(monkeypatch)

    pool = BrowserPool()
    pool._playwright = MagicMock(chromium=chromium)
    got = await pool._ensure_proxy_browser()
    assert got is browser
    assert pool._proxy_browser is None


def _session_pool(monkeypatch, *names):
    from pawgrab.engine import browser

    monkeypatch.setattr(browser, "_SESSION_REAP_INTERVAL_S", 0.01)
    pool = browser.BrowserPool()
    for name in names:
        ctx = MagicMock(close=AsyncMock(), new_page=AsyncMock(side_effect=lambda: MagicMock(close=AsyncMock())))
        pool._session_contexts[name] = ctx
        pool._session_last_used[name] = 0.0
    return pool


async def test_idle_session_browsers_are_closed_by_age(monkeypatch):
    from pawgrab.engine import browser

    pool = _session_pool(monkeypatch, "old", "used")
    old = pool._session_contexts["old"]
    monkeypatch.setattr(browser, "_SESSION_IDLE_S", time.monotonic() / 2)
    page = await pool.acquire_session_page("used")
    pool._session_last_used["used"] = 0.0
    reaper = pool._session_reaper
    await asyncio.sleep(0.05)
    old.close.assert_awaited_once()
    assert list(pool._session_contexts) == ["used"]
    await pool.release_session_page(page)
    await asyncio.sleep(0.05)
    assert "used" in pool._session_contexts
    pool._session_last_used["used"] = 0.0
    await asyncio.wait_for(reaper, 1)
    assert not pool._session_contexts
    await pool._teardown()


async def test_session_cap_spares_sessions_in_use(monkeypatch):
    monkeypatch.setattr(settings, "browser_max_sessions", 2)
    pool = _session_pool(monkeypatch, "busy", "idle")
    await pool.acquire_session_page("busy")
    pool._session_last_used.update(busy=1.0, idle=2.0)
    async with pool._session_lock:
        await pool._evict_idle_sessions()
    assert list(pool._session_contexts) == ["busy"]
    await pool._teardown()
    assert pool._session_reaper is None
