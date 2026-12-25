import json
import struct
import time
import zlib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.api import brand as brand_api
from pawgrab.config import settings
from pawgrab.engine import brand, fetcher
from pawgrab.engine.assets import AssetTooLargeError, fetch_asset
from pawgrab.engine.brand import find_address, find_contacts, find_key_pages, find_language, find_name, find_organizations, find_socials, judge_industry, stated_industry
from pawgrab.engine.images import UnsafeImageError, load_image, read_pixels
from pawgrab.engine.logos import _markup_candidates, icon_candidates
from pawgrab.engine.site_profile import Site, homepage_urls, parse_page
from pawgrab.models.brand import BrandRequest, normalize_domain
from pawgrab.utils.text import parse_document
from pawgrab.utils.url_safety import SSRFError
from tests.conftest import LocalHandler


def _png(width, height, rgba):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\0" + bytes(rgba) * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


LOGO_SVG = b"""<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 40" onload="alert(1)">
<script>alert(2)</script><foreignObject><iframe src="https://evil.test"/></foreignObject>
<a href="javascript:alert(3)"><rect width="60" height="40" fill="#c2410c"/></a><image href="https://evil.test/pixel.png"/></svg>"""
HOME = """<html lang="en-GB"><head><title>Handmade kites | Oakfield Kites</title>
<meta name="description" content="Kites sewn by hand on the Yorkshire coast since 1984.">
<link rel="stylesheet" href="/site.css"><link rel="apple-touch-icon" sizes="180x180" href="/touch.png"><link rel="icon" href="/fake.png">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Organization","name":"Oakfield Kites","telephone":"+44 1723 555 0100",
"sameAs":["https://www.instagram.com/oakfieldkites"],"address":{"@type":"PostalAddress","streetAddress":"4 Harbour Row","addressLocality":"Whitby",
"postalCode":"YO21 3PU","addressCountry":"GB"}}</script>
</head><body><header><a href="/"><img src="/logo.svg" alt="Oakfield Kites logo"></a><a href="/"><img src="/icon-cart.png"></a><a href="/contact">Contact us</a></header>
<h1>Kites that fly</h1><p>Every kite is cut, sewn and tested on the beach before it leaves the workshop.</p>
<a class="btn" href="/shop">Shop kites</a><footer><a href="https://x.com/share?url=a">Share</a></footer></body></html>"""
CSS = """:root{--brand-primary:#c2410c} body{background:#fffaf5;color:#1c1917;font-family:"Karla",sans-serif}
h1{font-size:3rem;font-weight:700} .btn{background:var(--brand-primary);color:#fff;padding:12px 24px;border-radius:8px}
@font-face{font-family:Karla;src:url(/karla.woff2) format("woff2");font-weight:400}"""
PAGES = {
    "/": ("text/html", HOME.encode()),
    "/site.css": ("text/css", CSS.encode()),
    "/logo.svg": ("image/svg+xml", LOGO_SVG),
    "/touch.png": ("image/png", _png(180, 180, (194, 65, 12, 255))),
    "/icon-cart.png": ("image/png", _png(64, 64, (0, 0, 0, 255))),
    "/fake.png": ("image/png", b"<html><script>alert(1)</script></html>"),
    "/contact": ("text/html", b"<html><body><p>Write to hello@127.0.0.1 or <a href='mailto:Orders@oakfield.test?subject=Hi'>orders</a>.</p></body></html>"),
    "/bare": ("text/html", b"<html><body><p>Nothing about the owner is published on this page at all.</p></body></html>"),
}


class _Handler(LocalHandler):
    def do_GET(self):  # noqa: N802
        self.server.seen.append(self.path)
        kind, body = self.server.pages.get(self.path, ("text/html", b""))
        target = {"/inside": "http://169.254.169.254/latest/meta-data", **self.server.moved}.get(self.path)
        self.reply(body, 302 if target else 200 if body else 404, kind, **({"Location": target} if target else {}))


@pytest.fixture
async def web(serve, monkeypatch):
    server = serve(_Handler)
    server.pages, server.moved = dict(PAGES), {}
    monkeypatch.setattr(settings, "respect_robots", False)
    monkeypatch.setattr(settings, "session_warming", False)
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(brand_api, "homepage_urls", lambda domain: [f"{server.base}/"])
    fetcher._sessions.clear()
    yield server
    await fetcher.close_sessions()


def _site(html, url="https://www.oakfield.test/", **headers):
    return Site(url, html, parse_document(html), url, headers=headers)


async def test_brand_reports_only_what_the_site_publishes(client, web, fake_redis):
    body = (await client.post("/brand", json={"email": "sam@oakfield.test"})).json()
    assert (body["name"]["value"], body["name"]["source"]) == ("Oakfield Kites", "structured data")
    assert body["language"]["value"] == "en-GB" and body["method"] == "css"
    assert body["address"]["city"] == "Whitby" and body["address"]["region"] is None
    assert body["industry"] is None and body["slogan"] is None
    assert [s["platform"] for s in body["socials"]] == ["instagram"]
    assert [(i["type"], i["format"], i["width"]) for i in body["logos"]] == [("logo", "svg", 120), ("icon", "png", 180)]
    primary = body["colors"][0]
    assert (primary["hex"], primary["role"]) == ("#c2410c", "primary")
    assert {"button", "logo", "--brand-primary"} <= set(primary["sources"])
    assert body["fonts"][0]["faces"][0]["url"] == f"{web.base}/karla.woff2"
    assert {(c["value"], c["source"]) for c in body["contacts"]} == {("+44 1723 555 0100", "structured data")}


async def test_contact_pages_fill_missing_details(client, web, fake_redis):
    web.pages["/"] = ("text/html", HOME.replace('"telephone":"+44 1723 555 0100",', "").encode())
    contacts = (await client.post("/brand", json={"domain": "oakfield.test"})).json()["contacts"]
    assert [(c["value"], c["page_url"]) for c in contacts] == [("orders@oakfield.test", f"{web.base}/contact")]


async def test_single_page_reads_no_other_page_and_invents_nothing(client, web, fake_redis):
    body = (await client.post("/brand", json={"url": f"{web.base}/bare"})).json()
    assert [body[k] for k in ("name", "description", "language", "industry", "address")] == [None] * 5
    assert body["logos"] == body["contacts"] == body["socials"] == body["colors"] == body["fonts"] == []
    assert "No logo or icon could be read" in body["warnings"]


async def test_second_call_is_served_from_the_cache(client, web, fake_redis):
    first = (await client.post("/brand", json={"domain": "oakfield.test"})).json()
    count = len(web.seen)
    second = (await client.post("/brand", json={"domain": "oakfield.test"})).json()
    assert len(web.seen) == count and second.pop("cache_hit") and not first.pop("cache_hit")
    assert first == second
    assert not (await client.post("/brand", json={"domain": "oakfield.test", "cache_ttl": 0})).json()["cache_hit"]


async def test_contact_page_on_another_site_is_not_the_brands(client, web, fake_redis):
    web.pages["/"] = ("text/html", HOME.replace('"telephone":"+44 1723 555 0100",', "").encode())
    web.moved["/contact"] = f"http://localhost:{web.server_port}/vendor"
    web.pages["/vendor"] = ("text/html", b"<body><a href='mailto:sales@formvendor.test'>Mail</a><a href='tel:+15550100200'>Call</a></body>")
    assert (await client.post("/brand", json={"domain": "oakfield.test"})).json()["contacts"] == []
    assert "/vendor" in web.seen


async def test_unparsable_addresses_do_not_lose_the_rest(client, web, fake_redis):
    broken = """<link rel="icon" sizes="%sx5" href="http://[icon"><style>@import url(http://[a);@font-face{font-family:A;src:url(http://[f)}
    .btn{border-width:;outline-color:color(srgb)} footer{background-color:color(srgb 1 0)}</style></head>""" % ("9" * 5000)
    links = '<footer><a href="http://[your-site]/privacy">Privacy</a><a href="/"><img src="http://[logo"></a></footer></body>'
    web.pages["/"] = ("text/html", HOME.replace("</head>", broken).replace("</body>", links).encode())
    for path in ("/brand", "/styleguide"):
        response = await client.post(path, json={"domain": "oakfield.test"})
        assert response.status_code == 200 and response.json()["colors"][0]["hex"] == "#c2410c"
    assert (await client.get("/logo/oakfield.test")).headers["x-logo-source"] == "header"


async def test_logo_chosen_while_another_failed_is_kept_only_briefly(client, web, fake_redis, monkeypatch):
    kept = []

    async def _keep(url, params, value, ttl):
        kept.append(ttl)

    async def _load(urls, **options):
        return Site(f"{web.base}/", HOME, parse_document(HOME), f"{web.base}/")

    monkeypatch.setattr(brand_api, "set_cached", _keep)
    monkeypatch.setattr(brand, "load_site", _load)
    assert (await client.get("/logo/oakfield.test")).headers["x-logo-type"] == "logo"
    del web.pages["/logo.svg"]
    assert (await client.get("/logo/oakfield.test")).headers["x-logo-type"] == "icon"
    assert kept == [settings.brand_cache_ttl, 3600]


async def test_dead_site_is_an_error_not_an_empty_brand(client, web, fake_redis):
    response = await client.post("/brand", json={"url": f"{web.base}/missing"})
    assert response.status_code == 502 and "404" in json.dumps(response.json())


async def test_feed_is_not_a_page(client, web, fake_redis):
    web.pages["/feed"] = ("application/rss+xml", b"<rss><channel><title>Oakfield</title></channel></rss>")
    response = await client.post("/styleguide", json={"url": f"{web.base}/feed"})
    assert response.status_code == 502 and "not a web page" in response.json()["error"]


async def test_private_address_is_refused(client):
    response = await client.post("/brand", json={"url": "http://169.254.169.254/"})
    assert response.status_code == 400


async def test_logo_endpoint_serves_a_rebuilt_svg_with_locked_down_headers(client, web, fake_redis):
    response = await client.get("/logo/oakfield.test")
    assert response.headers["content-type"] == "image/svg+xml" and response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"] and response.headers["x-logo-source"] == "header"
    assert b"#c2410c" in response.content
    assert not [w for w in (b"script", b"onload", b"foreign", b"evil", b"alert") if w in response.content.lower()]
    count = len(web.seen)
    assert (await client.get("/logo/oakfield.test")).content == response.content and len(web.seen) == count
    icon = await client.get("/logo/oakfield.test?type=icon")
    assert icon.headers["content-type"] == "image/png" and icon.content == PAGES["/touch.png"][1]


async def test_logo_endpoint_without_a_logo_or_domain(client, web, fake_redis):
    web.pages = {"/": PAGES["/bare"]}
    assert (await client.get("/logo/oakfield.test")).status_code == 404
    assert (await client.get("/logo/not_a_domain")).status_code == 422


async def test_assets_stay_public_and_bounded(web, monkeypatch):
    web.pages["/big"] = ("image/png", b"x" * 5000)
    with pytest.raises(Exception, match=r"(?i)too large|exceeded"):
        await fetch_asset(f"{web.base}/big", limit=1000, accept="*/*")
    with pytest.raises(AssetTooLargeError):
        await fetch_asset("data:image/png;base64," + "A" * 5000, limit=1000, accept="*/*")
    monkeypatch.setattr(settings, "allow_private_urls", False)
    monkeypatch.setattr("pawgrab.utils.url_safety._ip_blocked", lambda ip: str(ip) != "127.0.0.1")
    with pytest.raises(SSRFError):
        await fetch_asset(f"{web.base}/inside", limit=1000, accept="*/*")


@pytest.mark.parametrize("email", ["a@gmail.com", "a@yahoo.co.uk", "a@Outlook.com", "a@mailinator.com", "nobody", "a@b@acme.com", "a@localhost"])
def test_emails_that_name_no_company_are_refused(email):
    with pytest.raises(ValidationError):
        BrandRequest(email=email)


def test_exactly_one_target():
    for targets in ({}, {"domain": "acme.com", "email": "a@acme.com"}):
        with pytest.raises(ValidationError, match="exactly one"):
            BrandRequest(**targets)


def test_domains_are_normalized():
    assert normalize_domain(" https://WWW.Acme.com/path?q=1 ") == "www.acme.com"
    assert normalize_domain("bücher.de") == "xn--bcher-kva.de" and normalize_domain("straße.de") == "xn--strae-oqa.de"
    for bad in ("acme", "127.0.0.1", "acme.com:8080", "user@acme.com", "a..com"):
        with pytest.raises(ValueError):
            normalize_domain(bad)
    assert homepage_urls("mail.acme.co.uk")[2] == "https://acme.co.uk/"
    assert "https://github.io/" not in homepage_urls("oakfield.github.io")


def test_sites_on_a_shared_host_are_separate():
    site = _site("<title>Kites | Oakfield</title>", "https://oakfield.github.io/")
    assert site.is_own("https://oakfield.github.io/a") and not site.is_own("https://someone.github.io/") and not site.is_own("http://[bad")
    assert find_name(site, [], {}).value == "Oakfield"


def test_very_deep_pages_are_cut():
    html, tree, cut = parse_page("<body><p>Top</p>" + "<div>" * 3000 + "Bottom</body>")
    assert cut and "Top" in html and "Bottom" not in html and "Bottom" not in tree.text_content()
    assert not parse_page("<body>" + "<div>" * 100 + "Bottom</body>")[2]


def test_dark_variant_in_a_picture_is_a_candidate():
    picture = "<picture><source media='(prefers-color-scheme: dark)' srcset='/dark.png 2x'><source media='(prefers-color-scheme: dark)' srcset=' '><img src='/logo.png'></picture>"
    found = _markup_candidates(_site(f"<header><a href='/'>{picture}</a></header>"))
    assert [(c.url.rpartition("/")[2], c.background) for c in found] == [("logo.png", None), ("dark.png", "dark")]
    assert icon_candidates(_site("<link rel=icon sizes=any href=/i.svg>"))[0].source == "icon"


def test_costly_or_unmeasured_images_are_not_drawn():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">%s</svg>'
    copies = '<g id="a">' + '<rect width="9" height="9"/>' * 900 + "</g>" + '<use href="#a"/>' * 900
    for body in (copies, f'<path d="M0 0{"L99 99L0 50" * 50_000}" stroke="#000" stroke-width="50"/>'):
        assert read_pixels(load_image((svg % body).encode())) == ([], None)
    assert read_pixels(load_image(b"\xff\xd8\xff\xff" + b"\0" * 60)) == ([], None)


@pytest.mark.parametrize(
    "svg",
    [
        b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
        b"<svg xmlns='http://www.w3.org/2000/svg'>" + b"<g/>" * 3000 + b"</svg>",
        b"<html><body><svg></svg></body></html>",
        b"<svg",
    ],
)
def test_unsafe_svg_is_refused(svg):
    with pytest.raises(UnsafeImageError):
        load_image(svg)


def test_svg_cleaning_drops_references_and_nested_copies():
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 9 9">
    <style>@import url(//evil.test/a.css); .a{fill:#0f766e;background:url(//evil.test)}</style>
    <defs><g id="x"><path d="M0 0h9v9z"/></g><g id="y"><use href="#x"/><use href="#x"/></g></defs>
    <use xlink:href="#x"/><use href="#y"/><use href="https://evil.test/s.svg#a"/><path class="a" d="M0 0h1z" stroke="url(//evil.test)"/>
    <image href="data:image/svg+xml,&lt;svg onload='alert(1)'/&gt;"/><animate attributeName="href" to="javascript:alert(1)"/></svg>"""
    clean = load_image(svg).data
    assert b"evil" not in clean and b"javascript" not in clean and b"animate" not in clean and b"<image" not in clean and b"#y" not in clean
    assert b'href="#x"' in clean and b"#0f766e" in clean


def test_logo_background_is_read_from_its_pixels():
    shape = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="40" height="40" fill="%s"/></svg>'
    backgrounds = [read_pixels(load_image((shape % color).encode()))[1] for color in ("#ffffff", "#000000", "#2563eb")]
    assert backgrounds == ["dark", "light", "any"]
    assert read_pixels(load_image(_png(20, 20, (255, 0, 0, 255)))) == ([((255, 0, 0, 1.0), 1.0)], "any")


def test_image_type_comes_from_the_bytes():
    webp = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\0" * 8 + (99).to_bytes(3, "little") + (49).to_bytes(3, "little")
    assert [(i.format, i.width, i.height) for i in (load_image(webp), load_image(_png(3, 2, (0, 0, 0, 255))))] == [("webp", 100, 50), ("png", 3, 2)]
    for body in (b"%PDF-1.7", b"<html></html>", b"", b"\x89PNG\r\n\x1a\n"):
        with pytest.raises(UnsafeImageError):
            load_image(body)


def test_name_prefers_the_part_of_the_title_that_matches_the_domain():
    assert find_name(_site("<title>Best tents of the year | Oakfield</title>"), [], {}).value == "Oakfield"
    assert find_name(_site("<title>Best tents of the year</title>"), [], {}) is None


def test_other_organizations_are_not_mistaken_for_the_owner():
    ld = '<script type="application/ld+json">{"@type":"Organization","name":"%s","url":"%s","industry":"Toys"}</script>'
    site = _site("<body>" + ld % ("Some Customer", "https://customer.test") + ld % ("Oakfield Kites", "https://oakfield.test") + "</body>")
    assert [o["name"] for o in find_organizations(site)] == ["Oakfield Kites"]
    assert stated_industry(find_organizations(site)).value == "Toys"
    assert stated_industry([{"@type": "Dentist"}]).value == "Dentist"


def test_socials_skip_share_links_and_single_posts():
    links = [
        "https://twitter.com/intent/tweet?text=a",
        "https://www.linkedin.com/company/oakfield/",
        "https://x.com/someone_else",
        "https://x.com/oakfield",
        "https://www.youtube.com/watch?v=1",
    ]
    site = _site("<body><footer>" + "".join(f"<a href='{u}'>x</a>" for u in links) + "</footer></body>")
    assert {s.platform: s.url for s in find_socials(site, [])} == {"linkedin": links[1], "x": links[3]}


def test_contacts_rank_role_mailboxes_over_names_in_text():
    html = "<body><p>Write to info@oakfield.test or ask jane.doe@oakfield.test or bob@elsewhere.test</p><a href='tel:+441723555010'>01723 555010</a></body>"
    found = {c.value: c.confidence for c in find_contacts(parse_document(html), "https://oakfield.test/", [])}
    assert "bob@elsewhere.test" not in found and "+441723555010" in found
    assert found["info@oakfield.test"] > 0.7 > 0.5 > found["jane.doe@oakfield.test"]


def test_address_element_needs_to_look_like_an_address():
    assert find_address(parse_document("<address>By the editors</address>"), "https://a.test/", []) is None
    found = find_address(parse_document("<address>4 Harbour Row, Whitby YO21 3PU Tel: 01723 555010</address>"), "https://a.test/", [])
    assert found.formatted == "4 Harbour Row, Whitby YO21 3PU" and found.street is None
    assert find_address(parse_document("<address>Grand Hotel, 4 Harbour Row, Telford</address>"), "https://a.test/", []).formatted == "Grand Hotel, 4 Harbour Row, Telford"


def test_language_and_key_pages():
    site = _site("<body><a href='/ueber'>Über uns</a><a href='/impressum'>Impressum</a><a href='https://other.test/privacy'>Privacy</a></body>", **{"content-language": "de, en"})
    assert (find_language(site).value, find_language(site).source) == ("de", "Content-Language header")
    assert find_key_pages(site) == {"about": "https://www.oakfield.test/ueber", "imprint": "https://www.oakfield.test/impressum"}


async def test_llm_industry_needs_a_quote_from_the_page(monkeypatch):
    site = _site("<body><p>We sew sport kites by hand and ship them worldwide.</p></body>")
    reply = {"industry": "Toys", "quote": "We sew sport kites by hand"}

    async def _extract(content, prompt, json_schema):
        return reply

    monkeypatch.setattr(brand, "get_provider", lambda: SimpleNamespace(extract=_extract))
    assert (await judge_industry(site, None)).source == "LLM"
    reply["quote"] = "The leading maker of kites in Europe"
    assert await judge_industry(site, None) is None


async def test_failing_llm_leaves_a_warning(monkeypatch):
    site = _site("<body><p>Text</p></body>")
    for error, warnings in ((LLMNotConfiguredError("none"), []), (RuntimeError("secret detail"), ["Industry not judged: RuntimeError"])):

        async def _fail(*args, _error=error):
            raise _error

        monkeypatch.setattr(brand, "judge_industry", _fail)
        response = SimpleNamespace(industry=None, description=None, warnings=[])
        await brand._industry(site, response, [], time.monotonic() + 30)
        assert response.warnings == warnings and response.industry is None
