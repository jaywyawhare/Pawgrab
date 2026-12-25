import asyncio
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from patchright.async_api import async_playwright

from pawgrab.engine import access, live_session, profiles
from pawgrab.engine.browser import BrowserPool
from pawgrab.engine.css import StyleSheets
from pawgrab.engine.fetcher import _fetch_with_browser
from pawgrab.engine.measure import MEASURE_JS
from pawgrab.engine.scrape_service import build_response
from pawgrab.engine.styleguide import build_styleguide, read_measured
from pawgrab.models.common import OutputFormat
from pawgrab.models.render import RenderOptions
from pawgrab.models.scrape import PageAction
from pawgrab.utils import url_safety
from pawgrab.utils.color import to_hex
from pawgrab.utils.url_safety import DomainNotAllowedError, SSRFError

SECRET = {"Authorization": "Bearer S", "X-Api-Key": "K"}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append((self.headers["Host"].split(":")[0], self.path, {k.lower(): v for k, v in self.headers.items()}))
        body = self.server.pages.get(self.path, "<p>hello</p>")
        if self.path.startswith("/slow"):
            time.sleep(1)
        self.send_response(302 if self.path.startswith("/to-") else 200)
        if self.path.startswith("/to-"):
            self.send_header("Location", body)
            body = ""
        self.send_header("Content-Type", "text/javascript" if self.path.endswith(".js") else "text/html")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())


def _serve(ip):
    server = ThreadingHTTPServer((ip, 0), _Handler)
    server.seen, server.pages = [], {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def web(monkeypatch):
    try:
        public, inside = _serve("127.0.0.1"), _serve("127.0.0.2")
    except OSError:
        pytest.skip("needs a second loopback address")
    monkeypatch.setattr("pawgrab.engine.browser.async_playwright", async_playwright)
    monkeypatch.setattr(url_safety, "_ip_blocked", lambda a: str(a) != "127.0.0.1")
    monkeypatch.setattr(url_safety, "_BLOCKED_HOSTNAMES", frozenset())

    async def _resolve(host):
        return ["127.0.0.2" if host in ("inside.test", "127.0.0.2") else "127.0.0.1"]

    monkeypatch.setattr(url_safety, "_resolve", _resolve)
    monkeypatch.setattr("pawgrab.engine.browser._public_hosts", {})
    monkeypatch.setattr("pawgrab.engine.robots._fetch_robots", AsyncMock(return_value=None))
    public.inside = inside
    public.url = lambda path, host="site.test": f"http://{host}:{(inside if host == 'inside.test' else public).server_port}{path}"
    yield public
    for server in (public, inside):
        server.shutdown()
        server.server_close()


@pytest.fixture
async def pool(web):
    async with async_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
    pool = BrowserPool(pool_size=1)
    await pool.start()
    yield pool
    await pool.stop()


def _sent(web, path):
    """Which of the caller's secrets reached *path*, by host."""
    return [(host, h.get("authorization"), h.get("x-api-key"), h.get("cookie")) for host, p, h in web.seen if p == path]


YES, NO = ("Bearer S", "K", "c=1"), (None, None, None)


async def test_credentials_stay_on_the_site(web, pool):
    web.pages.update(
        {
            "/to-other": web.url("/landed", "other.test"),
            "/to-www": web.url("/landed-www", "www.site.test"),
            "/to-self": "/landed-self",
            "/to-img": web.url("/img-landed", "other.test"),
            "/to-frame": web.url("/frame-landed", "other.test"),
            "/to-and-back": web.url("/to-back", "other.test"),
            "/to-back": web.url("/returned"),
            "/page": f"""<img src=/img><img src=/to-img><img src={web.url("/img3", "other.test")}>
                <iframe src=/frame></iframe><iframe src=/to-frame></iframe><iframe src={web.url("/frame3", "other.test")}></iframe>
                <script>fetch('/xhr')</script>""",
        }
    )
    for session_id in (None, "s1"):
        web.seen.clear()
        for path in ("/to-other", "/to-www", "/to-self", "/to-and-back", "/page"):
            result = await _fetch_with_browser(web.url(path), pool=pool, timeout=20_000, session_id=session_id, headers={**SECRET, "X-Plain": "1"}, cookies={"c": "1"})
            assert result.status_code == 200 and not result.action_warnings
        for path in ("/to-other", "/to-self", "/landed-self", "/returned", "/page", "/img", "/to-img", "/frame", "/to-frame", "/xhr"):
            assert _sent(web, path) == [("site.test", *YES)], path
        assert _sent(web, "/landed-www") == [("www.site.test", *YES)]
        for path in ("/landed", "/to-back", "/img-landed", "/img3", "/frame-landed", "/frame3"):
            assert _sent(web, path) == [("other.test", *NO)], path


async def test_nothing_on_a_page_reaches_a_private_address(web, pool):
    inside = web.url("", "inside.test")
    ws, port = inside.replace("http", "ws"), web.inside.server_port
    web.pages.update(
        {
            "/to-inside": f"{inside}/hop",
            "/sw.js": f"""self.addEventListener('install', e => e.waitUntil(Promise.allSettled([
                fetch('{inside}/from-worker', {{mode: 'no-cors'}}), fetch('/worker-ran')])))""",
            "/page": f"""<img src=/to-inside><img src={inside}/direct><iframe src=/to-inside></iframe><script>
                new WebSocket('{ws}/socket'); new WebSocket('ws://127.0.0.2:{port}/socket');
                navigator.sendBeacon('/to-inside');
                const pc = new RTCPeerConnection({{iceServers: [{{urls: 'turn:127.0.0.2:{port}?transport=tcp', username: 'u', credential: 'p'}}]}});
                pc.createDataChannel('x'); pc.createOffer().then(o => pc.setLocalDescription(o));
                fetch('/script-ran')</script>""",
        }
    )
    accepted = []
    process = web.inside.process_request
    web.inside.process_request = lambda request, client: (accepted.append(client), process(request, client))
    for session_id, headers in ((None, None), ("s1", None), (None, {"X-Plain": "1"})):
        await _fetch_with_browser(web.url("/page"), pool=pool, timeout=20_000, session_id=session_id, headers=headers)
    assert len(_sent(web, "/script-ran")) == 3
    web.pages["/sw"] = "<script>navigator.serviceWorker.register('/sw.js')</script>"
    page = await pool.new_isolated_page()
    await page.goto(web.url("/sw", "localhost"))
    for _ in range(50):
        if _sent(web, "/worker-ran"):
            break
        await asyncio.sleep(0.1)
    await pool.release_isolated_page(page)
    assert _sent(web, "/worker-ran")
    assert accepted == []


async def test_rebinding_name_reaches_the_checked_address(web, pool, monkeypatch):
    answers = {"rebind.test": ["127.0.0.1", "127.0.0.1"]}

    async def _resolve(host):
        known = answers.get(host, ["127.0.0.1"])
        return [known.pop(0) if known else "127.0.0.2"]

    monkeypatch.setattr(url_safety, "_resolve", _resolve)
    web.pages["/page"] = f"<img src={web.url('/a', 'rebind.test')}>"
    await _fetch_with_browser(web.url("/page"), pool=pool, timeout=20_000)
    assert [h for h, *_ in _sent(web, "/a")] == ["rebind.test"]
    assert web.inside.seen == []


async def test_redirect_to_a_private_address_is_named_as_such(web, pool):
    web.pages["/to-inside"] = web.url("/hop", "inside.test")
    with pytest.raises(SSRFError):
        await _fetch_with_browser(web.url("/to-inside"), pool=pool, timeout=20_000)
    with pytest.raises(SSRFError):
        await live_session.start(pool, web.url("/to-inside"), 20_000, ["markdown"])
    assert web.inside.seen == []
    assert not live_session._LIVE


async def test_allowing_private_addresses_removes_the_filter(web, monkeypatch, pool):
    await pool.stop()
    monkeypatch.setattr(url_safety.settings, "allow_private_urls", True)
    await pool.start()
    assert not pool.filters_egress
    result = await _fetch_with_browser(f"http://127.0.0.2:{web.inside.server_port}/x", pool=pool, timeout=20_000)
    assert "hello" in result.html


async def test_own_proxy_replaces_the_filter(web, pool):
    """The test server stands in for an HTTP proxy: it gets the absolute URL."""
    proxy = f"http://127.0.0.1:{web.server_port}"
    for session_id in (None, "s1"):
        web.seen.clear()
        await _fetch_with_browser("http://other.test/via", pool=pool, timeout=20_000, proxy_url=proxy, session_id=session_id)
        assert "http://other.test/via" in [path for _, path, _ in web.seen]


async def test_live_session_waits_and_stuck_pages_end(web, pool, monkeypatch):
    sid, _ = await live_session.start(pool, web.url("/page"), 20_000, ["markdown"])
    t0 = time.monotonic()
    out = await live_session.interact_code(sid, [PageAction(type="wait", amount=600_000), PageAction(type="scroll", direction="down")], 1_000, ["markdown"])
    assert time.monotonic() - t0 < 5
    assert len(out["action_warnings"]) == 2
    monkeypatch.setattr(live_session, "_RENDER_TIMEOUT_S", 1.0)
    with pytest.raises(TimeoutError):
        await live_session.interact_code(sid, [PageAction(type="execute_js", text="while (true) {}")], 1_000, ["markdown"])
    assert live_session._LIVE[sid]["busy"] == 0
    async with asyncio.timeout(10):
        assert await live_session.close(sid)


async def test_actions_wait_for_the_page_they_open(web, pool):
    web.pages |= {
        "/form": "<h1>Form</h1><a id=file download href=/slow-file>file</a><form action=/to-slow><button id=go>Go</button></form>",
        "/to-slow?": "/slow-account",
        "/slow-account": "<h1>Account</h1><p>Welcome <b>back</b></p><a id=next href=/slow-end>next</a>",
        "/slow-end": "<h1>The end</h1>",
    }
    sid, _ = await live_session.start(pool, web.url("/form"), 20_000, [])
    t0 = time.monotonic()
    out = await live_session.interact_code(sid, [PageAction(type="click", selector="#file")], 20_000, ["text"])
    assert out["title"] == "Form"
    assert time.monotonic() - t0 < 10
    out = await live_session.interact_code(sid, [PageAction(type="click", selector="#go")], 20_000, ["text", "markdown"])
    assert out["current_url"] == web.url("/slow-account")
    assert "Welcome **back**" in out["markdown"]
    assert "Welcome back" in out["text"] and "#" not in out["text"]
    out = await live_session.interact_code(sid, [PageAction(type="click", selector="#next")], 20_000, ["markdown"])
    assert out["current_url"] == web.url("/slow-end") and not out["action_warnings"]
    await live_session.close(sid)
    result = await _fetch_with_browser(web.url("/form"), pool=pool, timeout=20_000, actions=[PageAction(type="click", selector="#go"), PageAction(type="click", selector="#next")])
    assert "The end" in result.html and not result.action_warnings


@pytest.mark.parametrize("title", ["Blue mugs", "Blue mugs - Shop", "Something else"])
async def test_article_keeps_the_page_heading(web, pool, title):
    prose = "<p>" + "Our mugs are made by hand, fired twice and glazed in a deep blue. " * 12 + "</p>"
    web.pages["/article"] = f"<title>{title}</title><nav><a href=/>Home</a></nav><main><article><h1>Blue mugs</h1>{prose}<h2>Care</h2>{prose}</article></main>"
    result = await _fetch_with_browser(web.url("/article"), pool=pool, timeout=20_000)
    markdown = build_response(result, formats=[OutputFormat.MARKDOWN], include_metadata=True).markdown
    assert markdown.startswith("# Blue mugs\n") and markdown.count("Blue mugs") == 1
    assert "## Care" in markdown


async def test_pool_leaves_no_port_or_task_behind(web, pool):
    await _fetch_with_browser(web.url("/x"), pool=pool, timeout=20_000, session_id="s1")
    port = int(pool._egress.url.rsplit(":", 1)[1])
    before = pool._session_reaper
    await pool.stop()
    assert before.done() and not pool.filters_egress
    with pytest.raises(ConnectionRefusedError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass


async def test_styles_are_measured_in_the_light_theme(web, pool):
    web.pages["/style"] = """<html><head><style>:root{color-scheme:light dark} body{background:#fef3c7;color:#1f2937}
    @media (prefers-color-scheme:dark){body{background:#000;color:#fff}} header a{color:inherit}
    .btn{display:inline-block;padding:10px 20px;border-radius:calc(infinity * 1px);background:#be123c;color:#fff;box-shadow:0 0 0 0 transparent,0 1px 2px #0003}</style></head>
    <body><header><a href="/"><svg class="logo" width="80" height="20" viewBox="0 0 80 20"><path d="M0 0h80v20H0z" fill="currentColor"/></svg></a></header>
    <h1>Measured heading</h1><p>A paragraph that is long enough to count as body text.</p><a class="btn" href="/buy">Buy now</a></body></html>"""
    result = await _fetch_with_browser(web.url("/style"), pool=pool, timeout=20_000, measure_script=MEASURE_JS)
    facts = read_measured(result.measured)
    guide = build_styleguide(facts, StyleSheets())
    button = guide["components"].button_primary
    assert guide["mode"] == "light" and to_hex(facts.background) == "#fef3c7"
    assert (button.background_color, button.padding, button.border_radius, button.box_shadow) == ("#be123c", "10px 20px", "9999px", "rgba(0, 0, 0, 0.2) 0px 1px 2px 0px")
    assert guide["typography"]["h1"].font_size == "32px"
    assert facts.logos[0]["kind"] == "svg" and "rgb(31, 41, 55)" in facts.logos[0]["value"]
    page = await pool.acquire()
    assert await page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
    await pool.release(page)


async def test_profile_keeps_a_login_between_sessions_and_on_its_site(web, pool, fake_redis):
    web.pages["/login"] = "<script>document.cookie='sid=1; path=/'; localStorage.setItem('tok', 'T')</script><p>in</p>"
    web.pages["/me"] = f"<p id=t></p><img src={web.url('/pixel', 'other.test')}><script>document.querySelector('#t').textContent = 'token ' + localStorage.getItem('tok')</script>"
    sid, _ = await live_session.start(pool, web.url("/login"), 20_000, [], profile="site", save_profile=True)
    assert (await live_session.end(sid))["profile_saved"]
    sid, page = await live_session.start(pool, web.url("/me"), 20_000, ["markdown"], profile="site")
    assert "token T" in page["markdown"]
    assert await live_session.close(sid)
    browser_pool, wait_for_js, _ = await profiles.apply("site", web.url("/me"), browser_pool=pool, wait_for_js=None, cookies=None)
    assert wait_for_js is True
    result = await _fetch_with_browser(web.url("/me"), pool=browser_pool, timeout=20_000)
    assert "token T" in result.html
    assert _sent(web, "/me") == [("site.test", None, None, "sid=1")] * 2
    assert {cookie for *_, cookie in _sent(web, "/pixel")} == {None}
    assert not pool._proxy_browser.contexts


@pytest.mark.parametrize("limits", [{"blocked_domains": ("other.test",)}, {"allowed_domains": ("site.test",)}, {}])
async def test_a_page_shows_nothing_from_a_domain_its_key_may_not_read(web, pool, limits):
    away = web.url("", "other.test")
    web.pages["/page"] = f"<p>hello</p><img src={away}/style><script>fetch('{away}/data')</script>"
    web.pages.update({"/data": "zebra data", "/frame": "<p>zebra frame</p>", "/cors": "zebra cors"})
    script = f"""const f = document.createElement('iframe'); f.src = '{away}/frame'; document.body.append(f);
        fetch('{away}/cors').then(r => r.text()).then(t => document.body.append(t))"""
    actions = [PageAction(type="execute_js", text=script), PageAction(type="wait", amount=1500)]
    with access.acting_as(access.ApiKey(id="k", **limits)):
        result = await _fetch_with_browser(web.url("/page"), pool=pool, timeout=20_000, actions=actions, capture_mhtml=True, render=RenderOptions(network_urls=["*"]))
    reached = {path for host, path, _ in web.seen if host == "other.test"}
    assert {"/style", "/data"} <= reached and ("/frame" in reached, "/cors" in reached) == (not limits, not limits)
    bodies = " ".join(str(r["body"]) for r in result.network_responses)
    assert ("zebra" in bodies, b"zebra" in result.mhtml_data, "zebra" in result.html) == (not limits,) * 3


async def test_a_frame_that_redirects_to_a_refused_domain_ends_the_fetch(web, pool):
    web.pages.update({"/page": "<iframe src=/to-other></iframe>", "/to-other": web.url("/frame", "other.test"), "/frame": "secret"})
    key = access.ApiKey(id="k", blocked_domains=("other.test",))
    with access.acting_as(key), pytest.raises(DomainNotAllowedError):
        await _fetch_with_browser(web.url("/page"), pool=pool, timeout=20_000, capture_screenshot=True)


async def test_a_live_page_shows_no_frame_from_a_refused_domain(web, pool):
    web.pages["/page"] = f"<p>hello</p><iframe src={web.url('/frame', 'other.test')}></iframe>"
    with access.acting_as(access.ApiKey(id="k", allowed_domains=("site.test",))):
        session_id, _ = await live_session.start(pool, web.url("/page"), 20_000, ["html"])
        script = PageAction(type="execute_js", text=f"await fetch('{web.url('/cors', 'other.test')}')")
        result = await live_session.interact_code(session_id, [script], 20_000, ["html"])
        assert result["action_warnings"] and not [path for host, path, _ in web.seen if host == "other.test"]
        assert await live_session.screenshot(session_id)
        await live_session.close(session_id)
