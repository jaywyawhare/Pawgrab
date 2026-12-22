import asyncio
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from patchright.async_api import async_playwright

from pawgrab.engine import live_session
from pawgrab.engine.browser import BrowserPool
from pawgrab.engine.fetcher import _fetch_with_browser
from pawgrab.models.scrape import PageAction
from pawgrab.utils import url_safety
from pawgrab.utils.url_safety import SSRFError

SECRET = {"Authorization": "Bearer S", "X-Api-Key": "K"}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append((self.headers["Host"].split(":")[0], self.path, {k.lower(): v for k, v in self.headers.items()}))
        body = self.server.pages.get(self.path, "<p>hello</p>")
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


async def test_pool_leaves_no_port_or_task_behind(web, pool):
    await _fetch_with_browser(web.url("/x"), pool=pool, timeout=20_000, session_id="s1")
    port = int(pool._egress.url.rsplit(":", 1)[1])
    before = pool._session_reaper
    await pool.stop()
    assert before.done() and not pool.filters_egress
    with pytest.raises(ConnectionRefusedError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass
