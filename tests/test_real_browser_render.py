import asyncio
import base64
import io
import json
import re
import threading
import time

import pytest
from PIL import Image

from pawgrab.engine import profiles
from pawgrab.engine.fetcher import FetchResult, _fetch_with_browser
from pawgrab.models.render import RenderOptions
from pawgrab.queue import manager, worker
from tests.test_real_browser import _Handler, pool, web  # noqa: F401

PROSE = "The river rises in the northern hills and crosses three provinces before it meets the sea. " * 12
ARTICLE = f"<main><h1>River report</h1><p>{PROSE}</p></main>"
FIXED = "position:fixed;z-index:9999;background:#fff"


class _ApiHandler(_Handler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: 1\n\n")
            self.wfile.flush()
            self.server.stopped.wait(30)
            self.close_connection = True
            return
        if not self.path.startswith("/api/"):
            return super().do_GET()
        self.server.seen.append(("site.test", self.path, {}))
        body, content_type = self.server.api[self.path]
        extra = {"Set-Cookie": "sid=SECRET"}
        if "/members/" in self.path:
            extra = {"Content-Disposition": "attachment"} if self.path.endswith("download") else {}
            if "login=1" not in self.headers.get("Cookie", ""):
                body, content_type, extra = b"<p>Please log in</p>", "text/html", {}
        self.send_response(200)
        for name, value in {"Content-Type": content_type, "Content-Length": str(len(body)), **extra}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
async def scrape(web, pool, client, monkeypatch):  # noqa: F811
    await pool.release_isolated_page(await pool.new_isolated_page())
    web.RequestHandlerClass = _ApiHandler
    web.api = {}
    web.stopped = threading.Event()

    async def _pool():
        return pool

    monkeypatch.setattr("pawgrab.api.scrape.try_browser_pool", _pool)

    async def _scrape(html, status=200, path="/page", host="site.test", **options):
        web.pages["/page"] = f"<!doctype html><html><head><title>t</title></head><body>{html}</body></html>"
        resp = await client.post("/scrape", json={"url": web.url(path, host), "timeout": 20_000, "cache_ttl": 0, "formats": ["markdown", "text"], **options})
        assert resp.status_code == status, resp.text
        return resp.json()

    yield _scrape
    web.stopped.set()


async def test_capture_follows_a_challenge_that_clears(scrape, web):  # noqa: F811
    web.pages["/real"] = f"<body style='background:#0f0'>{ARTICLE}</body>"
    check = "<title>Just a moment...</title><script src='/cdn-cgi/challenge-platform/x.js'></script><script>setTimeout(() => location.replace('/real'), 9500)</script>"
    result = await scrape(check, screenshot=True, wait_for_selector="main h1")
    assert "River report" in result["markdown"] and not result["warnings"]
    assert _image(result).convert("RGB").getpixel((2, 2)) == (0, 255, 0)


def _image(result):
    return Image.open(io.BytesIO(base64.b64decode(result["screenshot_base64"])))


async def test_every_pooled_page_can_be_captured(web, pool):  # noqa: F811
    """Pooled pages are tabs of one window, and only the front one is painted."""
    pool._pages.put_nowait(await pool._new_stealth_page())
    web.pages["/page"] = ARTICLE

    async def _shoot():
        return await _fetch_with_browser(web.url("/page"), pool=pool, timeout=20_000, capture_screenshot=True)

    results = [await _shoot(), await _shoot(), *await asyncio.gather(_shoot(), _shoot(), _shoot())]
    assert all(result.screenshot_bytes for result in results)


async def test_screenshot_area_and_format(scrape):
    page = f"<body style='margin:0;background:#fff'><div id=box style='width:120px;height:50px;background:#f00'></div>{ARTICLE}<div style='height:3000px'></div>"
    shot = {"screenshot": True, "viewport": {"width": 800, "height": 600}}
    for options, size, kind in (
        ({"screenshot_fullpage": False}, (800, 600), "PNG"),
        ({"screenshot_options": {"selector": "#box", "format": "jpeg", "quality": 60}}, (120, 50), "JPEG"),
        ({"screenshot_options": {"clip": {"x": 10, "y": 1000, "width": 200, "height": 100}, "format": "webp", "quality": 50}}, (200, 100), "WEBP"),
    ):
        image = _image(await scrape(page, **shot, **options))
        assert (image.size, image.format) == (size, kind)
    full = _image(await scrape(page, **shot))
    assert full.size[0] == 800 and full.size[1] > 3000
    missing = await scrape(page, screenshot=True, screenshot_options={"selector": "#nope"})
    assert missing["screenshot_base64"] is None and any("#nope" in w for w in missing["warnings"])
    outside = await scrape(page, screenshot=True, screenshot_options={"clip": {"x": 0, "y": 90_000, "width": 5, "height": 5}})
    assert any("outside" in w for w in outside["warnings"])


async def test_a_page_taller_than_the_limit_is_cut(scrape):
    result = await scrape("<div style='height:60000px'>tall</div>", screenshot=True, viewport={"width": 1000, "height": 600})
    assert _image(result).size == (1000, 40_000)
    assert any("first 40000" in w for w in result["warnings"])


async def test_formats_with_a_side_limit_are_cut_too(scrape):
    for style, kind, size in (("height:120000px", "jpeg", (300, 65_500)), ("width:20000px;height:50px", "webp", (16_383, 300))):
        options = {"viewport": {"width": 300, "height": 300}, "screenshot_options": {"format": kind}}
        result = await scrape(f"<style>body{{margin:0}}</style><div style='{style}'>x</div>", screenshot=True, **options)
        assert _image(result).size == size and any("shows the first" in w for w in result["warnings"])


async def test_a_screenshot_that_hangs_leaves_time_to_read(scrape):
    result = await scrape("<title>gone</title><script>onload = () => document.body.remove()</script>", screenshot=True, timeout=12_000)
    assert not result["screenshot_base64"] and any("Screenshot failed" in w for w in result["warnings"])


async def test_color_scheme_and_settled_animations(scrape):
    page = """<style>body{margin:0;background:#fff} @media (prefers-color-scheme: dark){body{background:#000}}
        #a{width:50px;height:50px;background:#00f;animation:in 30s forwards} @keyframes in{from{opacity:0}to{opacity:1}}</style><div id=a></div>"""
    for scheme, pixel in (("dark", 0), ("light", 255)):
        assert _image(await scrape(page, screenshot=True, color_scheme=scheme)).convert("RGB").getpixel((300, 200)) == (pixel,) * 3
    options = {"selector": "#a", "settle_animations": True}
    assert _image(await scrape(page, screenshot=True, screenshot_options=options)).convert("RGB").getpixel((25, 25)) == (0, 0, 255)


async def test_waiting(scrape):
    late = ARTICLE + "<p id=late hidden>arrived late</p><script>setTimeout(() => {late.hidden = false}, 1200)</script>"
    assert "arrived late" in (await scrape(late, wait_for_selector="#late", only_main_content=False))["text"]
    started = time.monotonic()
    missed = await scrape(ARTICLE, wait_for_selector="#never", timeout=12_000)
    assert time.monotonic() - started < 12
    assert "River report" in missed["markdown"] and any("wait_for_selector" in w for w in missed["warnings"])
    assert not (await scrape(ARTICLE, wait_until="domcontentloaded"))["warnings"]


async def test_a_script_redirect_while_waiting(scrape, web):  # noqa: F811
    web.pages["/real"] = f"<body>{ARTICLE}<p id=x>target</p></body>"
    for delay in (0, 30):
        page = f"<script>onload = () => setTimeout(() => location.replace('/real'), {delay})</script>moving"
        assert "target" in (await scrape(page, wait_for_selector="#x", only_main_content=False))["text"]


async def test_a_page_that_never_goes_quiet_is_still_read(scrape):
    polling = ARTICLE + "<script>setInterval(() => fetch('/p' + Math.random()), 200)</script>"
    result = await scrape(polling, block_popups=True, screenshot=True, timeout=12_000)
    assert "River report" in result["markdown"] and result["screenshot_base64"]


async def test_thousands_of_popups(scrape):
    page = f"""<script>onload = () => document.body.insertAdjacentHTML('beforeend',
        `<div class=modal style='{FIXED};inset:0'>Accept cookies <button>OK</button></div>`.repeat(6000))</script>"""
    assert "River report" in (await scrape(ARTICLE + page, block_popups=True))["markdown"]


async def test_consent_frames_that_never_load(scrape):
    frames = "".join(f"<iframe name=consent{i} src=/slow{i}></iframe>" for i in range(10))
    result = await scrape(ARTICLE + frames, block_popups=True, wait_until="domcontentloaded", timeout=12_000)
    assert "River report" in result["markdown"]


async def test_a_stored_session_takes_viewport_and_color_scheme(pool, web):  # noqa: F811
    web.pages["/page"] = "<p id=o></p><script>o.textContent = `${innerWidth} ${outerWidth} ${matchMedia('(prefers-color-scheme: dark)').matches}`</script>"
    render = RenderOptions(viewport={"width": 700, "height": 500}, color_scheme="light")
    changed = await _fetch_with_browser(web.url("/page"), pool=pool, session_id="s", render=render)
    assert "700 700 false" in changed.html
    after = await _fetch_with_browser(web.url("/page"), pool=pool, session_id="s")
    assert "700" not in after.html and "true" in after.html


@pytest.mark.parametrize("platform", ["macos", "windows"])
async def test_phone_agrees_with_itself(scrape, web, monkeypatch, platform):  # noqa: F811
    monkeypatch.setattr("pawgrab.engine.fingerprint.settings.fingerprint_platform", platform)
    probe = """<meta name=viewport content="width=device-width"><p id=o></p><script>
        const gl = document.createElement('canvas').getContext('webgl');
        const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
        o.textContent = JSON.stringify([navigator.userAgent, navigator.platform, navigator.maxTouchPoints, innerWidth, screen.width, outerWidth,
            matchMedia('(pointer: coarse)').matches, 'ontouchstart' in window, navigator.vendor, ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null,
            navigator.userAgentData ? [navigator.userAgentData.mobile, navigator.userAgentData.platform] : null])</script>"""
    out = (await scrape(probe + ARTICLE, mobile=True, only_main_content=False))["text"]
    line = next(x for x in out.splitlines() if x.startswith('["Mozilla'))
    ua, name, touch, inner, screen, outer, coarse, events, vendor, _, hints = json.loads(line)
    sent = [h for _, p, h in web.seen if p == "/page"][-1]
    assert sent["user-agent"] == ua and "Mobile" in ua
    assert touch == 5 and inner == screen == outer and inner < 450 and coarse and events
    if platform == "windows":
        assert "Android" in ua and name.startswith("Linux arm") and vendor == "Google Inc."
        assert sent["sec-ch-ua-mobile"] == "?1" and sent["sec-ch-ua-platform"] == '"Android"'
        assert hints in (None, [True, "Android"])
    else:
        assert "iPhone" in ua and name == "iPhone" and vendor == "Apple Computer, Inc." and hints is None
        assert "sec-ch-ua" not in sent


POPUPS = {
    "declines": f"""<div id=cc class=cookie-banner style="{FIXED};bottom:0;left:0;right:0">We use cookies to track you.
        <button onclick="fetch('/accepted')">Accept all</button><button onclick="fetch('/declined');cc.remove()">Reject all</button></div>""",
    "consent in shadow root": """<div id=host></div><script>host.attachShadow({mode:'open'}).innerHTML =
        '<div style="position:fixed;inset:auto 0 0 0;background:#fff">We value cookies and consent <button onclick="fetch(`/accepted`)">Accept</button></div>'</script>""",
    "newsletter": f"""<div class=backdrop style="position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:900"></div>
        <div class=modal style="{FIXED};top:20%;left:30%;width:40%">Subscribe to our newsletter tracking 10% off <input type=email>
        <button aria-label=Close onclick="this.parentNode.remove()">x</button></div><style>body{{overflow:hidden}}</style>""",
    "late dialog": f"""<script>setTimeout(() => document.body.insertAdjacentHTML('beforeend',
        '<div role=dialog style="{FIXED};inset:20%">Cookies: we track you. <button>Accept</button></div>'), 600)</script>""",
}


@pytest.mark.parametrize("name", POPUPS)
async def test_popups_go_and_the_article_stays(scrape, web, name):  # noqa: F811
    page = "<style>body{background:#fff}</style>" + ARTICLE + POPUPS[name]
    result = await scrape(page, block_popups=True, only_main_content=False, screenshot=True, screenshot_fullpage=False)
    assert "River report" in result["markdown"] and result["text"].count("northern hills") == 12
    assert "track" not in result["text"] and "consent" not in result["text"]
    paths = [p for _, p, _ in web.seen]
    assert "/accepted" not in paths and ("/declined" in paths) is (name == "declines")
    image = _image(result).convert("RGB")
    assert image.getpixel((image.width - 5, 5)) == (255, 255, 255), "the backdrop is still there"


KEPT = {
    "recipe": "<div class='cookie-recipe'><h2>Oat cookies</h2><p>Mix and allow to cool, or bake as you prefer.</p><a href=/more>Next recipe</a></div>",
    "footer link": "<ul><li id=consent-footer-link><a href=#c>Cookie settings</a></li></ul>",
    "sticky nav": "<header style='position:sticky;top:0'><nav><a href=/a>Mountain section</a></nav></header>",
    "sidebar": "<aside style='position:fixed;left:0;top:0;width:200px'><a href=/b>Chapter list</a></aside>",
    "generic id": "<div id=ccc><h2>Coastal College</h2><a href=/x>Courses</a></div>",
    "policy": "<div class=privacy-policy><p>Privacy policy: we store a cookie when you sign in.</p><a href=/x>Manage your account</a></div>",
    "sticky contents": "<div style='position:sticky;top:0'>On this page: what is a cookie, how to accept them, consent rules <a href=#a>Settings guide</a></div>",
    "docs sidebar": "<div style='position:fixed;left:0;top:0;width:200px'>Topics <a href=/c>Cookies</a> <a href=/s>Settings</a> <a href=/k>Consent rules</a></div>",
    "login form": f"<div class=login-modal style='{FIXED};inset:10%'>Log in to continue reading <input type=password><button aria-label=Close>x</button></div>",
    "age gate": f"<div role=dialog style='{FIXED};inset:0'>Are you over 18? <button>Yes</button><button>No</button></div>",
}


async def test_content_and_walls_are_left_alone(scrape):
    kept = {"recipe": "Oat cookies", "footer link": "Cookie settings", "sticky nav": "Mountain section", "sidebar": "Chapter list"}
    kept |= {"generic id": "Coastal College", "policy": "Privacy policy", "sticky contents": "On this page", "docs sidebar": "Topics"}
    for name, wanted in kept.items():
        result = await scrape(KEPT[name] + ARTICLE, block_popups=True, only_main_content=False)
        assert wanted in result["text"], name
        assert "River report" in result["markdown"]
    for name in ("login form", "age gate"):
        result = await scrape(ARTICLE + KEPT[name], block_popups=True)
        assert any("left in place" in w for w in result["warnings"]), name


async def test_an_app_that_fills_a_fixed_container_is_not_a_popup(scrape):
    app = "<style>body{background:#fff}</style><div id=app style='position:fixed;inset:0;overflow:auto'><h1>River report</h1><p>" + PROSE + "</p><button>Menu</button>%s</div>"
    banner = "We use cookies to track you all day long. <button>Accept</button>"
    for name, inner in {
        "banner": f"<div style='position:fixed;bottom:0'>{banner}</div>",
        "declines": f"<div class=cookie-banner>{banner}<button onclick='this.parentNode.remove()'>Reject all</button></div>",
        "recipe": "<p>Bake the cookies and allow to cool.</p>",
        "newsletter": "<footer>Join our newsletter <input type=email><button>Go</button></footer>",
    }.items():
        text = (await scrape(app % inner, block_popups=True, only_main_content=False))["text"]
        assert text.count("northern hills") == 12 and "track you" not in text, name


async def test_a_pdf_address_is_still_read(scrape, web, monkeypatch):  # noqa: F811
    document = base64.b64decode((await scrape(ARTICLE, pdf=True))["pdf_base64"])
    fetched = []

    async def _http(url, **kwargs):
        fetched.append(url)
        return FetchResult("", 200, url, content_bytes=document)

    monkeypatch.setattr("pawgrab.engine.fetcher._fetch_with_curl", _http)
    web.api = {"/api/doc": (document, "application/pdf")}
    result = await scrape("", path="/api/doc", block_ads=True)
    assert "River report" in result["markdown"] and fetched == [web.url("/api/doc")]


def _picture():
    picture = io.BytesIO()
    Image.new("RGB", (300, 200), "red").save(picture, "PNG")
    return picture.getvalue()


@pytest.fixture
async def login(scrape, web, fake_redis):  # noqa: F811
    """A saved profile that is signed in to the /api/members/ files."""
    document = base64.b64decode((await scrape(ARTICLE, pdf=True))["pdf_base64"])
    web.api = {f"/api/members/{name}": (document, "application/pdf") for name in ("inline", "download")}
    web.api["/api/members/picture"] = (_picture(), "image/png")
    cookie = {"name": "login", "value": "1", "domain": "localhost", "path": "/", "expires": -1, "httpOnly": True, "secure": False, "sameSite": "Lax"}
    storage = {"origin": web.url("", "localhost"), "localStorage": [{"name": "tok", "value": "T"}]}
    await profiles.put("members", {"cookies": [cookie], "origins": [storage]})
    return "members"


async def test_a_profile_reaches_files_and_goes_with_a_phone(scrape, login):
    probe = """<meta name=viewport content='width=device-width'><p id=o></p><script>o.textContent = `${innerWidth} ${/Mobile/.test(navigator.userAgent)}
        ${localStorage.getItem('tok')} ${matchMedia('(prefers-color-scheme: dark)').matches}`.replace(/\\s+/g, ' ')</script>"""
    page = await scrape(probe + ARTICLE, host="localhost", profile=login, mobile=True, color_scheme="light", only_main_content=False)
    width, *seen = next(line for line in page["text"].splitlines() if line.endswith("false")).split()
    assert int(width) < 450 and seen == ["true", "T", "false"]
    for path, options in (("inline", {}), ("download", {}), ("inline", {"mobile": True, "document": {"include_pages": True}, "raw_base64": True})):
        result = await scrape("", path=f"/api/members/{path}", host="localhost", profile=login, **options)
        assert "River report" in result["markdown"] and result["document"]["format"] == "pdf"
        assert bool(result["document"]["pages"]) == bool(result["raw_base64"]) == bool(options)
    listed = (await scrape("", path="/api/members/inline", host="localhost", profile=login, network_urls=["*/inline"]))["network_responses"]
    assert listed[0]["body"] is None and "viewer" in listed[0]["error"]
    picture = await scrape("", path="/api/members/picture", host="localhost", profile=login)
    assert (picture["document"]["format"], picture["document"]["width"]) == ("image", 300)
    shot = await scrape("", path="/api/members/download", host="localhost", profile=login, screenshot=True)
    assert "River report" in shot["markdown"] and any("No screenshot" in w for w in shot["warnings"])


async def test_a_file_that_cannot_be_downloaded_is_not_silent(scrape, login, web, monkeypatch):  # noqa: F811
    async def _refused(url, **kwargs):
        raise ConnectionError("reset")

    monkeypatch.setattr("pawgrab.engine.fetcher._fetch_with_curl", _refused)
    web.api["/api/doc"] = web.api["/api/members/inline"]
    for _ in range(2):
        result = await scrape("", path="/api/doc", block_ads=True, cache_ttl=60)
        assert any("could not be downloaded" in w for w in result["warnings"]) and not result["cache_hit"]


async def test_a_crawl_takes_the_rendering_options_and_a_profile(login, web, pool):  # noqa: F811
    root = web.url("/start", "localhost")
    probe = "<p id=o></p><script>o.textContent = `size ${innerWidth} ${localStorage.getItem('tok')}`</script>"
    web.pages |= {"/start": f"<body>{ARTICLE}{probe}<a href=/next>next</a></body>", "/next": f"<body>{ARTICLE.replace('River', 'Lake')}{probe}</body>"}
    options = {"viewport": {"width": 700, "height": 500}, "screenshot": True, "screenshot_options": {"selector": "h1", "format": "jpeg"}}
    options |= {"profile": login, "network_urls": ["*/next"], "raw_html": True, "only_main_content": False}
    job_id = await manager.create_job(root, 2, 2, ["text"], extra={"options": json.dumps({"scrape_options": options})})
    await worker.crawl_job({"browser_pool": pool}, job_id, root, 2, 2, '["text"]')
    job = await manager.get_job(job_id)
    assert job.pages_scraped == 2, job.error
    first, second = (r.model_dump() for r in job.results)
    for page in (first, second):
        assert "size 700 T" in page["text"] and "<script>" in page["raw_html"] and _image(page).format == "JPEG"
    assert first["network_responses"] == [] and second["network_responses"][0]["status"] == 200


async def test_a_wanted_popup_is_kept(scrape):
    page = ARTICLE + f"<div id=promo class=modal style='{FIXED};inset:30%'>Subscribe to our newsletter</div>"
    result = await scrape(page, block_popups=True, screenshot=True, screenshot_options={"selector": "#promo"})
    assert result["screenshot_base64"]


async def test_ads_are_not_requested(scrape, web):  # noqa: F811
    page = ARTICLE + f"<img src='{web.url('/ad.png', 'ads.doubleclick.net')}'><img src=/photo.png><ins class=adsbygoogle>Buy this mattress</ins>"
    result = await scrape(page, block_ads=True, only_main_content=False)
    paths = [p for _, p, _ in web.seen]
    assert "/photo.png" in paths and "/ad.png" not in paths
    assert "mattress" not in result["text"] and "River report" in result["markdown"]


async def test_an_ad_network_can_be_the_page(scrape, web, client):  # noqa: F811
    web.pages["/home"] = f"<body><script src=/own.js></script>{ARTICLE}</body>"
    resp = await client.post("/scrape", json={"url": web.url("/home", "www.raptive.com"), "block_ads": True, "cache_ttl": 0})
    assert resp.status_code == 200 and "River report" in resp.json()["markdown"]
    assert "/own.js" in [p for _, p, _ in web.seen]


async def test_open_streams_do_not_hold_back_other_bodies(scrape, web):  # noqa: F811
    web.api = {"/api/items": (b"[1]", "application/json")}
    page = ARTICLE + "<script>for (let i = 0; i < 4; i++) new EventSource('/slow' + i); setTimeout(() => fetch('/api/items'), 500)</script>"
    found = {r["url"].rpartition("/")[2]: r for r in (await scrape(page, network_urls=["*/slow*", "*/api/*"]))["network_responses"]}
    assert found["items"]["body"] == [1] and "did not finish" in found["slow0"]["error"]


async def test_network_bodies(scrape, web):  # noqa: F811
    web.api = {
        "/api/items": (b'{"items": [1, 2]}', "application/json"),
        "/api/big": (b"x" * (3 * 1024 * 1024), "text/plain"),
        "/api/skip": (b"no", "text/plain"),
    }
    inside = web.url("/api/items", "inside.test")
    page = ARTICLE + f"<script>for (const u of ['/api/items', '/api/big', '/api/skip', '{inside}']) fetch(u).catch(() => {{}})</script>"
    result = await scrape(page, network_urls=["*/api/items", "*/api/big"])
    found = {r["url"].rpartition("/")[2]: r for r in result["network_responses"]}
    assert len(result["network_responses"]) == len(found) == 2
    assert found["items"]["body"] == {"items": [1, 2]} and found["items"]["encoding"] == "json"
    assert found["big"]["truncated"] and len(found["big"]["body"]) == 2 * 1024 * 1024 and found["big"]["size"] == 3 * 1024 * 1024
    assert "SECRET" not in str(found["items"]) and web.inside.seen == []
    assert (await scrape(ARTICLE, network_urls=["*/none"]))["network_responses"] == []


async def test_pdf_paper(scrape):
    for options, size in (({}, (612, 792)), ({"pdf_options": {"format": "A4", "landscape": True}}, (842, 595))):
        data = base64.b64decode((await scrape(ARTICLE, pdf=True, **options))["pdf_base64"])
        box = re.search(rb"/MediaBox \[0 0 ([\d.]+) ([\d.]+)\]", data)
        assert tuple(map(float, box.groups())) == pytest.approx(size, abs=2)


async def test_a_viewport_does_not_outlive_its_request(scrape):
    probe = "<p id=o></p><script>o.textContent = `size ${innerWidth}x${innerHeight}`</script>" + ARTICLE
    assert "size 700x500" in (await scrape(probe, viewport={"width": 700, "height": 500}, only_main_content=False))["text"]
    assert "size 700x500" not in (await scrape(probe, wait_for_js=True, only_main_content=False))["text"]
