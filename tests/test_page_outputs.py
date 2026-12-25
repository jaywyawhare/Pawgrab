import base64
import json
import struct
import zlib
from io import BytesIO

import pytest

from pawgrab.config import settings
from pawgrab.engine import fetcher, page_outputs
from pawgrab.engine.contacts import find_emails, find_phone_numbers
from pawgrab.engine.image_size import image_size
from pawgrab.engine.markdown_trim import trim_markdown
from pawgrab.engine.page_details import read_details
from pawgrab.engine.page_outputs import find_images, find_links, read_page
from pawgrab.engine.parse_rules import apply_rules, parse_number
from pawgrab.models.page_outputs import PageOutputOptions
from pawgrab.models.scrape import ScrapeRequest
from pawgrab.utils.text import parse_document
from pawgrab.utils.url_safety import SSRFError
from tests.conftest import LocalHandler

URL = "https://shop.example.com/catalog/index.html"


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\0" * ((width // 8 + 2) * height))) + chunk(b"IEND", b"")


def _links(body: str, url: str = URL):
    return find_links(parse_document(f"<html><body>{body}</body></html>"), url, url)


def _phones(body: str) -> list[str]:
    html = f"<html><body>{body}</body></html>"
    return [p.number for p in find_phone_numbers(parse_document(html), html)]


def _emails(body: str) -> list[str]:
    html = f"<html><body>{body}</body></html>"
    return find_emails(parse_document(html), html)


def test_links_carry_text_rel_and_scope():
    links = _links(
        """<a href="/a">First <b>page</b></a><a href="/a">again</a><a href="https://blog.example.com/x" rel="NoFollow ugc">Blog</a>
        <a href="https://other.org/"><img src="l.png" alt="Other site"></a><a href="//cdn.example.com/f.zip">File</a>
        <a href="#top">Top</a><a href="index.html#reviews">Reviews</a><a href="mailto:a@b.co">m</a><a href="javascript:void(0)">j</a><a href="http://[bad">x</a><a href="ftp://h/f">f</a>"""
    )
    assert [(link.url, link.text, link.rel, link.internal) for link in links] == [
        ("https://shop.example.com/a", "First page", [], True),
        ("https://blog.example.com/x", "Blog", ["nofollow", "ugc"], True),
        ("https://other.org/", "Other site", [], False),
        ("https://cdn.example.com/f.zip", "File", [], True),
    ]


def test_links_without_a_page_address_stay_relative():
    assert [(link.url, link.internal) for link in _links('<a href="b/c">x</a><a href="https://o.org/">y</a>', "")] == [("b/c", True), ("https://o.org/", False)]


def test_images_keep_the_largest_version_of_a_picture():
    tree = parse_document(
        """<body><img src="/p/cat-300x200.jpg" width="300" height="200"><img src="/p/cat-1024x683.jpg" alt="A cat">
        <img src="/cdn/dog?w=200&id=7" alt=""><img src="/cdn/dog?w=900&id=7"><img src="/cdn/dog?w=200&id=8">
        <img src="data:image/gif;base64,R0lGOD" data-src="/lazy.webp" width="100%" height="40px"><img src="/t.gif" width="1" height="1">
        <div style="background-image:url('/bg.png')"></div><video poster="/poster.jpg"></video><svg><image href="/v.svg" width="10" height="20"/></svg></body>"""
    )
    images = find_images(tree, URL)
    assert [(i.url.removeprefix("https://shop.example.com"), i.alt, i.width, i.height, i.dimensions, i.source) for i in images] == [
        ("/p/cat-1024x683.jpg", "A cat", None, None, None, "img"),
        ("/cdn/dog?w=900&id=7", "", None, None, None, "img"),
        ("/cdn/dog?w=200&id=8", None, None, None, None, "img"),
        ("/lazy.webp", None, None, 40, None, "img"),
        ("/bg.png", None, None, None, None, "background"),
        ("/poster.jpg", None, None, None, None, "poster"),
        ("/v.svg", None, 10, 20, "declared", "svg"),
    ]


@pytest.mark.parametrize("fmt", ["PNG", "GIF", "JPEG", "WEBP", "AVIF"])
def test_image_size_reads_real_files(fmt):
    image_module = pytest.importorskip("PIL.Image")
    out = BytesIO()
    try:
        image_module.new("RGB", (321, 123), "red").save(out, fmt)
    except (KeyError, OSError):
        pytest.skip(f"no {fmt} encoder")
    assert image_size(out.getvalue()) == (321, 123)


def test_image_size_of_other_files():
    lossless = b"RIFF\0\0\0\0WEBPVP8L\0\0\0\0\x2f" + struct.pack("<I", (49 << 14) | 99) + b"\0" * 10
    assert image_size(lossless) == (100, 50)
    assert image_size(b'<?xml version="1.0"?><svg xmlns="x" viewBox="0 0 24 12.4"><path/></svg>') == (24, 12)
    assert image_size(b'<svg width="30px" height="40" stroke-width="2">') == (30, 40)
    for broken in (b"", b"\x89PNG\r\n\x1a\n\0", b"\xff\xd8\xff", b"\xff\xd8\xff\xe0\0\0" * 50, b"RIFF1234WEBPVP8X", b"<html>", b"\0\0\0\x18ftypavif"):
        assert image_size(broken) is None


def test_emails_come_from_links_text_and_placeholders():
    encoded = "42" + "".join(f"{ord(c) ^ 0x42:02x}" for c in "hidden@site.org")
    found = _emails(
        f"""<a href="mailto:Sales@Shop.example.com,ops@shop.example.com?subject=hi%40there">Write</a><p>Or info@shop.example.com. sales@shop.EXAMPLE.com</p>
        <table><tr><td>a.b+c@x-y.co.uk</td><td>next</td></tr></table><a class="__cf_email__" data-cfemail="{encoded}">[email&#160;protected]</a>
        <img src="logo@2x.png"><p>logo@2x.png user@localhost a..b@x.com @handle me@site</p><script>var a = "tracking@sentry.io"</script>"""
    )
    assert found == ["Sales@shop.example.com", "ops@shop.example.com", "hidden@site.org", "info@shop.example.com", "a.b+c@x-y.co.uk"]


def test_email_scan_is_linear():
    assert _emails("a" * 400_000 + "@" + "b." * 100_000) == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('<a href="tel:+1-415-555-2671;ext=12">Call us</a> (415) 555-2671', ["+14155552671"]),
        ('<a href="tel:02079460958">020 7946 0958</a> +44 (0)20 7946 0958', ["+442079460958"]),
        ("Ring 415-555-2671 or 1.800.234.5678", ["+14155552671", "+18002345678"]),
        ("Tel: 030 901820 Fax: 030 9018299", ["030901820", "0309018299"]),
        ("<td>Phone</td><td>98765 43210</td>", ["9876543210"]),
        ("Phone: <span>+91 98765 43210</span> 2024", ["+919876543210"]),
        ("+49 30 901820", ["+4930901820"]),
        ("+20 2 2349 2092 / 2075", ["+20223492092"]),
        ("Telefon: 030/901820", ["030901820"]),
        ("+39 06 698 82019", ["+390669882019"]),
    ],
)
def test_phone_numbers_are_normalised(body, expected):
    assert _phones(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "ISBN 978-0-306-40615-7 and 4111 1111 1111 1111",
        "Order 4155552671, SKU 212-555-0123-44, version 1.800.234.5678.9",
        "2024-01-15 12:30, 192.168.100.200, 10.000.000",
        "+10 000 000 users, +20 000 000 more, +5%, C++ 1234567890",
        "Phone released 2024-01-15",
        "cells 1234567 and calls 2023 2024",
        "555-555-5555x and 222-222-2222",
        '<a href="tel:911">911</a><a href="tel:">x</a>',
        "<script>var phone = '415-555-2671'</script>",
    ],
)
def test_other_digits_are_not_phone_numbers(body):
    assert _phones(body) == []


def test_phone_extension_and_text():
    html = "<p>Office (415) 555-2671 ext. 204</p>"
    [phone] = find_phone_numbers(parse_document(html), html)
    assert (phone.number, phone.text, phone.extension) == ("+14155552671", "(415) 555-2671", "204")


def test_page_details():
    details = read_details(
        parse_document(
            """<html lang="en-GB"><head><title> Lamp
            | Shop</title><meta name="Description" content="A lamp"><meta name="robots" content="noindex"><link rel="canonical" href="/lamp">
            <link rel="shortcut icon" href="/f16.ico" sizes="16x16"><link rel="icon" href="/f64.png" sizes="32x32 64x64">
            <link rel="apple-touch-icon" href="/apple.png" sizes="180x180">
            <meta property="og:title" content="Lamp"><meta property="og:image" content="/1.png"><meta property="og:image" content="/2.png">
            <meta property="article:tag" content="light">
            <meta name="twitter:card" content="summary"><meta property="twitter:site" content="@shop">
            <script type="application/ld+json">{"@type":"Product","price":1e999,"name":"a\\ud800b","id":123456789012345678901234567890}</script>
            <script type="application/ld+json">//<![CDATA[
            [{"@type":"Thing"}]
            //]]></script><script type="application/ld+json">{broken}</script></head>
            <body><h1 id="top">Lamp</h1><h3>Size <em>and</em> weight</h3><h2></h2>
            <div itemscope itemtype="https://schema.org/Product"><span itemprop="name">Lamp</span><img itemprop="image" src="/l.jpg">
            <div itemprop="offers" itemscope itemtype="https://schema.org/Offer"><meta itemprop="price" content="12.50"><a itemprop="url" href="/buy">Buy</a></div>
            <span itemprop="color">red</span><span itemprop="color">blue</span></div></body></html>"""
        ),
        URL,
    )
    assert (details.title, details.description, details.language, details.robots) == ("Lamp | Shop", "A lamp", "en-GB", "noindex")
    assert (details.canonical, details.favicon) == ("https://shop.example.com/lamp", "https://shop.example.com/f64.png")
    assert details.open_graph == {"title": "Lamp", "image": ["/1.png", "/2.png"], "article:tag": "light"}
    assert details.twitter == {"card": "summary", "site": "@shop"}
    assert [(h.level, h.text, h.id) for h in details.headings] == [(1, "Lamp", "top"), (3, "Size and weight", None)]
    assert details.json_ld == [{"@type": "Product", "price": None, "name": "a?b", "id": "123456789012345678901234567890"}, [{"@type": "Thing"}]]
    assert details.microdata == [
        {
            "type": "https://schema.org/Product",
            "properties": {
                "name": "Lamp",
                "image": "https://shop.example.com/l.jpg",
                "offers": {"type": "https://schema.org/Offer", "properties": {"price": "12.50", "url": "https://shop.example.com/buy"}},
                "color": ["red", "blue"],
            },
        }
    ]
    details.model_dump_json()


def test_deep_structured_data_is_bounded():
    nested = "<div itemscope itemprop='x'>" * 3000
    html = f"<html><body>{nested}<script type='application/ld+json'>{'[' * 900}{']' * 900}</script></body></html>"
    json.loads(read_details(parse_document(html), URL).model_dump_json())


def test_microdata_that_multiplies_is_bounded():
    doubling = "<div itemscope itemprop='a b'>" * 28 + "<i itemprop='x y'>leaf</i>"
    repeated = "<div itemscope>" + "<div itemprop='a'>" * 200 + "word " * 20_000
    for body in (doubling, repeated):
        assert len(read_details(parse_document(f"<html><body>{body}</body></html>"), URL).model_dump_json()) < 2_000_000
    catalogue = "<div itemscope><div itemprop='list' itemscope>" + "<p itemprop='x'>some words here</p>" * 30_000 + "</div></div>"
    [item] = read_details(parse_document(catalogue), URL).microdata
    assert 10_000 < len(item["properties"]["list"]["properties"]["x"]) < 30_000
    small = read_details(parse_document("<div itemscope><b itemscope itemprop='author creator'><i itemprop='name'>Ann</i></b></div>"), URL)
    assert small.microdata == [{"properties": {"author": {"properties": {"name": "Ann"}}, "creator": {"properties": {"name": "Ann"}}}}]


def test_rules_stop_at_the_text_cap():
    html = "<div>" * 200 + "word " * 20_000
    values, warnings = _apply({"all": {"selector": "div", "type": "html", "multiple": True}}, html)
    assert sum(map(len, values["all"])) < 11_000_000 and "stopped early" in warnings[0]


PRODUCTS = """<html><head><base href="https://cdn.example.com/x/"></head><body><h1>All <b>books</b></h1>
<ul><li class="book new" id="b1"><h3><a href="one" title="One full">One</a></h3><p class="price">£1,051.77</p><input type="checkbox" checked></li>
<li class="book" id="b2"><h3><a href="two" title="Two full">Two</a></h3><p class="price">sold out</p><input type="checkbox"></li></ul></body></html>"""


def _apply(rules: dict, html: str = PRODUCTS):
    return apply_rules(html, ScrapeRequest(url=URL, parse_rules=rules).parse_rules, "https://cdn.example.com/x/")


def test_parse_rules_read_text_attributes_and_nested_lists():
    values, warnings = _apply(
        {
            "heading": "h1",
            "first": "h3 a@href",
            "as_written": {"selector": "h3 a", "attribute": "href", "type": "string"},
            "titles": {"selector": "h3 a", "attribute": "title", "multiple": True},
            "missing": "h6",
            "missing_list": {"selector": "h6", "multiple": True},
            "html": {"selector": "h1 b", "type": "html"},
            "books": {
                "selector": ".book",
                "multiple": True,
                "rules": {
                    "id": "@id",
                    "class": "@class",
                    "price": {"selector": ".price", "type": "number"},
                    "on": {"selector": "input", "attribute": "checked", "type": "boolean"},
                },
            },
        }
    )
    assert values == {
        "heading": "All books",
        "first": "https://cdn.example.com/x/one",
        "as_written": "one",
        "titles": ["One full", "Two full"],
        "missing": None,
        "missing_list": [],
        "html": "<b>books</b>",
        "books": [{"id": "b1", "class": "book new", "price": 1051.77, "on": True}, {"id": "b2", "class": "book", "price": None, "on": False}],
    }
    assert warnings == ["parse_rules 'books.price' matched text that is not a number"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("£51.77", 51.77),
        ("1,234.56 USD", 1234.56),
        ("1.234,56 €", 1234.56),
        ("1.234.567", 1234567),
        ("12,5 kg", 12.5),
        ("1,234", 1234),
        ("1.234", 1.234),
        ("₹12,34,567.50", 1234567.5),
        ("0,125", 0.125),
        ("1 234 567,89", 1234567.89),
        ("-$5.50", -5.5),
        ("A-5", 5),
        ("(3 reviews)", 3),
        ("No. of items: .75", 0.75),
        ("none", None),
        ("", None),
    ],
)
def test_parse_number(text, expected):
    assert parse_number(text) == expected


def test_parse_rules_stop_at_the_value_cap(monkeypatch):
    monkeypatch.setattr("pawgrab.engine.parse_rules._MAX_VALUES", 50)
    values, warnings = _apply({"all": {"selector": "p", "multiple": True}, "later": "p"}, "<p>x</p>" * 200)
    assert len(values["all"]) == 50 and values["later"] is None
    assert "stopped early" in warnings[0]


@pytest.mark.parametrize(
    "rules",
    [
        {},
        {"a": ""},
        {"a": "h1["},
        {"a": {}},
        {"a": 5},
        {"a": {"selector": "p", "unknown": 1}},
        {"a": {"selector": "p", "rules": {"b": "i"}, "type": "number"}},
        {f"f{i}": "p" for i in range(101)},
        {"a": {"selector": "p", "rules": {f"f{i}": "p" for i in range(100)}}},
        {
            "a": {
                "selector": "p",
                "rules": {"b": {"selector": "p", "rules": {"c": {"selector": "p", "rules": {"d": {"selector": "p", "rules": {"e": {"selector": "p", "rules": {"f": "p"}}}}}}}}},
            }
        },
    ],
)
async def test_invalid_parse_rules_are_refused(client, rules):
    assert (await client.post("/parse", json={"html": "<p>x</p>", "parse_rules": rules})).status_code == 422


def test_selector_containing_an_at_sign_is_not_shorthand():
    values, _ = _apply({"mail": 'a[href*="@x"]'}, '<a href="mailto:a@x.co">Mail</a>')
    assert values == {"mail": "Mail"}


MARKDOWN = """# Title

See [the *docs*](https://a.b/x_(y)) and `[code](z)`.

![Chart](https://a.b/c.png)

- [![Logo](l.png)](https://a.b/)
- [One](o)

```
[kept](as-is) ![x](y)
```"""


def test_trim_markdown():
    assert trim_markdown(MARKDOWN) == MARKDOWN
    no_links = trim_markdown(MARKDOWN, links=False)
    assert "See the *docs* and `[code](z)`." in no_links and "![Chart](https://a.b/c.png)" in no_links and "- ![Logo](l.png)\n- One" in no_links
    no_images = trim_markdown(MARKDOWN, images=False)
    assert "Chart" not in no_images and "Logo" not in no_images and "- [One](o)" in no_images and "\n\n\n" not in no_images
    assert "[the *docs*](https://a.b/x_(y))" in no_images
    for trimmed in (no_links, no_images):
        assert "[kept](as-is) ![x](y)" in trimmed


async def test_parse_endpoint_returns_outputs_within_the_selected_part(client):
    html = '<html><head><title>T</title><meta property="og:type" content="book"></head><body><nav><a href="/nav">Nav</a></nav>'
    html += '<main><a href="/m">Main link</a> mail me@x.org</main></body></html>'
    body = {"html": html, "url": URL, "css_selector": "main", "links": True, "emails": True, "page_metadata": True, "include_links": False, "parse_rules": {"nav": "nav"}}
    data = (await client.post("/parse", json=body)).json()
    assert [link["url"] for link in data["links"]] == ["https://shop.example.com/m"]
    assert data["emails"] == ["me@x.org"]
    assert data["page_metadata"]["open_graph"] == {"type": "book"}
    assert data["parsed"] == {"nav": None}
    assert data["markdown"] == "Main link mail me@x.org"
    assert data["images"] is None and data["phone_numbers"] is None


async def test_long_lists_are_cut_with_a_warning(client):
    html = "".join(f'<a href="/{i}">x</a> a{i}@x.org ' for i in range(5100))
    data = (await client.post("/parse", json={"html": html, "url": URL, "links": True, "emails": True})).json()
    assert (len(data["links"]), len(data["emails"])) == (5000, 500)
    assert data["warnings"] == ["links stopped at 5000", "emails stopped at 500"]


PAGE = (
    """<html><head><title>Café</title></head><body><main><h1>Café</h1><p>"""
    + "The committee published its full findings on the river project today. " * 30
    + """Call +1 415 555 2671. <a href="/next">More</a></p><img src="/known.png" width="5" height="6"><img src="/big.png" alt="Big"><img src="/hop.png"><img src="/gone.png">
    <img src="http://169.254.169.254/meta.png"></main></body></html>"""
).encode("latin-1")
PNG = _png(640, 480)
FONT = b"wOF2" + bytes(range(256)) * 4
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF"


class _Handler(LocalHandler):
    def do_GET(self):  # noqa: N802
        self.server.seen.append(self.path)
        status, kind, body, extra = 200, "text/html; charset=iso-8859-1", PAGE, {}
        match self.path:
            case "/font.woff2":
                kind, body = "font/woff2", FONT
            case "/big.png":
                kind, body = "image/png", PNG
            case "/doc.pdf":
                kind, body = "application/pdf", PDF
            case "/hop.png":
                status, extra["Location"] = 302, "http://169.254.169.254/latest"
            case "/gone.png" | "/robots.txt":
                status, body = 404, b""
        self.reply(body, status, kind, **extra)


@pytest.fixture
async def site(serve, monkeypatch):
    fetcher._sessions.clear()
    monkeypatch.setattr(settings, "session_warming", False)
    yield serve(_Handler)
    await fetcher.close_sessions()


async def test_scrape_returns_the_original_page(client, site):
    data = (await client.post("/scrape", json={"url": f"{site.base}/", "raw_html": True, "raw_base64": True, "phone_numbers": True, "include_images": False})).json()
    assert base64.b64decode(data["raw_base64"]["base64"]) == PAGE
    assert data["raw_base64"]["content_type"] == "text/html; charset=iso-8859-1" and data["raw_base64"]["size"] == len(PAGE)
    assert data["raw_html"] == PAGE.decode("latin-1")
    assert data["phone_numbers"][0]["number"] == "+14155552671"
    assert "![" not in data["markdown"] and "[More](" in data["markdown"]
    assert data["links"] is None


async def test_oversized_bodies_are_left_out(client, site, monkeypatch):
    monkeypatch.setattr(page_outputs, "MAX_RAW_BYTES", 100)
    data = (await client.post("/scrape", json={"url": f"{site.base}/", "raw_html": True, "raw_base64": True})).json()
    assert data["raw_html"] is None and data["raw_base64"] is None and data["success"]
    assert sum("left out" in warning for warning in data["warnings"]) == 2


async def test_binary_files_are_returned_only_when_bytes_are_asked_for(client, site):
    assert (await client.post("/scrape", json={"url": f"{site.base}/font.woff2"})).status_code == 502
    data = (await client.post("/scrape", json={"url": f"{site.base}/font.woff2", "raw_base64": True})).json()
    assert base64.b64decode(data["raw_base64"]["base64"]) == FONT
    assert data["raw_base64"]["content_type"] == "font/woff2" and data["markdown"] is None


async def test_image_sizes_are_probed_behind_the_address_guard(client, site, monkeypatch):
    from pawgrab.utils import url_safety

    real = url_safety.assert_public_url

    async def guard(url, **kwargs):
        await real(url, **kwargs)
        if "169.254" in url:
            raise SSRFError(url)

    monkeypatch.setattr(url_safety, "assert_public_url", guard)
    monkeypatch.setattr("pawgrab.utils.rate_limiter.assert_public_url", guard)
    data = (await client.post("/scrape", json={"url": f"{site.base}/", "image_dimensions": True})).json()
    assert [(i["url"].rpartition("/")[2], i["width"], i["height"], i["dimensions"]) for i in data["images"]] == [
        ("known.png", 5, 6, "declared"),
        ("big.png", 640, 480, "probed"),
        ("hop.png", None, None, None),
        ("gone.png", None, None, None),
        ("meta.png", None, None, None),
    ]
    assert "/known.png" not in site.seen and "/hop.png" in site.seen
    assert any("3 image(s) have no known size" in warning for warning in data["warnings"])


async def test_outputs_are_part_of_the_cache_key(client, site, fake_redis):
    body = {"url": f"{site.base}/", "cache_ttl": 60}
    plain = (await client.post("/scrape", json=body)).json()
    first = (await client.post("/scrape", json={**body, "links": True, "parse_rules": {"t": "h1"}})).json()
    again = (await client.post("/scrape", json={**body, "links": True, "parse_rules": {"t": "h1"}})).json()
    assert plain["links"] is None and first["links"][0]["text"] == "More" and not first["cache_hit"]
    assert again["cache_hit"] and again["links"] == first["links"] and again["parsed"] == {"t": "Café"}


_LD = '<script type="application/ld+json">'


@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    "html",
    [
        f'<div style="{"url(" * 100_000}">x</div>',
        f'<link rel="icon" href="/a" sizes="{"1" * 400_000}">',
        f"{_LD}{' ' * 400_000}</script>",
        f"{_LD}1]]>{' ' * 400_000}x</script>",
        '<div itemscope itemprop="a">' * 20_000,
    ],
    ids=["css urls", "icon sizes", "blank json-ld", "json-ld ending", "nested items"],
)
def test_hostile_markup_is_read_in_linear_time(html):
    read_page(html, URL, PageOutputOptions(images=True, page_metadata=True))


def test_reading_stops_at_the_time_budget(monkeypatch):
    monkeypatch.setattr(page_outputs, "_READ_BUDGET_S", 0)
    outputs, warnings = read_page('<a href="/a">A</a><a href="/b">B</a>' * 10, URL, PageOutputOptions(links=True, page_metadata=True))
    assert len(outputs.links) < 2 and outputs.page_metadata.microdata == []
    assert any("stopped early" in warning for warning in warnings)


def test_json_ld_wrappers_and_nested_items():
    html = f'{_LD}/*<![CDATA[*/{{"a":1}}/*]]>*/</script>{_LD}<!-- {{"a":2}} --></script>{_LD}//<![CDATA[\n{{"a":3}}\n//]]></script>{_LD}{{"a":4}};</script>'
    html += '<div itemscope itemtype="A"><p itemprop="x" itemscope><b itemprop="y">1</b></p><p itemscope itemtype="B"></p></div><p itemprop="z" itemscope itemtype="C"></p>'
    details = read_details(parse_document(html), URL)
    assert [block["a"] for block in details.json_ld] == [1, 2, 3, 4]
    assert [item["type"] for item in details.microdata] == ["A", "B", "C"]
    assert details.microdata[0]["properties"] == {"x": {"properties": {"y": "1"}}}


async def test_page_without_elements_keeps_its_result(client):
    data = (await client.post("/parse", json={"html": "<!-- -->", "links": True, "parse_rules": {"t": "h1"}})).json()
    assert data["success"] and data["links"] == [] and data["parsed"] == {"t": None}


@pytest.mark.parametrize(("path", "kind"), [("/big.png", "image/png"), ("/doc.pdf", "application/pdf")])
async def test_browser_downloads_and_viewers_still_return_the_file(client, site, monkeypatch, path, kind):
    """Browsers refuse to open a download, and show a PDF inside a page of their own."""

    async def browser(url, **kwargs):
        if kind == "application/pdf":
            return fetcher.FetchResult("<html><embed></html>", 200, url, used_browser=True, resp_headers={"content-type": kind}, body_bytes=b"<html>", screenshot_bytes=b"x")
        raise RuntimeError("Page.goto: Download is starting")

    async def pool():
        return object()

    monkeypatch.setattr(fetcher, "_fetch_with_browser", browser)
    monkeypatch.setattr("pawgrab.api.scrape.try_browser_pool", pool)
    body = {"url": f"{site.base}{path}", "wait_for_js": True}
    data = (await client.post("/scrape", json={**body, "raw_base64": True, "screenshot": True})).json()
    assert data["screenshot_base64"] is None and fetcher.FILE_IMAGES_WARNING in data["warnings"]
    assert base64.b64decode(data["raw_base64"]["base64"]) == (PNG if kind == "image/png" else PDF)
    assert data["raw_base64"]["content_type"] == kind
    if kind == "image/png":
        plain = (await client.post("/scrape", json=body)).json()
        assert plain["document"]["format"] == "image" and plain["warnings"]
