import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from pawgrab.config import settings
from pawgrab.engine.fetcher import FetchResult, close_sessions, fetch_page
from pawgrab.engine.product import read_product
from pawgrab.models.product import ProductResponse
from tests.conftest import LocalHandler

URL = "https://shop.example.com/p/trail-shoe"


def page(*blocks, title="Trail Shoe", head="", body="", lang="en"):
    scripts = "".join(f'<script type="application/ld+json">{b if isinstance(b, str) else json.dumps(b)}</script>' for b in blocks)
    return f'<html lang="{lang}"><head><title>{title} | Shop</title>{head}{scripts}</head><body><h1>{title}</h1>{body}</body></html>'


def read(html, url=URL, **kwargs):
    return ProductResponse(success=True, url=url, **read_product(html, url, **kwargs))


def offer(**extra):
    return {"@type": "Offer", "price": "89.90", "priceCurrency": "EUR", "availability": "https://schema.org/InStock", **extra}


def test_json_ld_product_in_graph_with_references():
    data = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebPage", "@id": URL, "mainEntity": {"@id": "#product"}},
            {"@type": "BreadcrumbList", "itemListElement": []},
            {"@type": "Brand", "@id": "#brand", "name": "Fjell"},
            {
                "@type": ["Product", "Thing"],
                "@id": "#product",
                "name": "Trail Shoe",
                "brand": {"@id": "#brand"},
                "description": "<p>Light &amp; grippy.</p>",
                "sku": "TS-1",
                "gtin13": "4006381333931",
                "image": [{"@type": "ImageObject", "url": "/a.jpg"}, "https://cdn.example.com/b.jpg", "/a.jpg"],
                "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4,6", "bestRating": "5", "reviewCount": "1,204"},
                "offers": offer(
                    priceSpecification=[{"@type": "UnitPriceSpecification", "priceType": "https://schema.org/StrikethroughPrice", "price": 120, "priceCurrency": "EUR"}]
                ),
            },
        ],
    }
    out = read(page(data))
    assert out.is_product_page
    product = out.product
    assert (product.name, product.brand, product.description) == ("Trail Shoe", "Fjell", "Light & grippy.")
    assert (product.price, product.list_price, product.currency, product.price_high) == (89.9, 120.0, "EUR", None)
    assert (product.rating, product.best_rating, product.review_count) == (4.6, 5.0, 1204)
    assert (product.sku, product.gtin, product.availability) == ("TS-1", "4006381333931", "in_stock")
    assert product.images == ["https://shop.example.com/a.jpg", "https://cdn.example.com/b.jpg"]
    assert set(out.sources.values()) == {"json_ld"}
    assert out.sources["price"] == "json_ld"


GROUP = {
    "@type": "ProductGroup",
    "name": "Trail Shoe",
    "productGroupID": "ts",
    "brand": "Fjell",
    "hasVariant": [
        {"@type": "Product", "sku": "TS-41", "size": "41", "color": "Red", "url": f"{URL}?size=41", "offers": offer(price=95, availability="OutOfStock")},
        {"@type": "Product", "sku": "TS-42", "size": "42", "color": "Red", "url": f"{URL}?size=42", "offers": offer(price=89)},
    ],
}


def test_product_group_reports_range_and_variants():
    product = read(page(GROUP)).product
    assert (product.price, product.price_high, product.availability) == (89.0, 95.0, "in_stock")
    assert [(v.sku, v.options, v.price, v.availability) for v in product.variants] == [
        ("TS-41", {"size": "41", "color": "Red"}, 95.0, "out_of_stock"),
        ("TS-42", {"size": "42", "color": "Red"}, 89.0, "in_stock"),
    ]


def test_product_group_uses_the_variant_in_the_url():
    product = read(page(GROUP), url=f"{URL}?utm_source=x&size=41").product
    assert (product.price, product.price_high, product.sku, product.availability) == (95.0, None, "TS-41", "out_of_stock")


def test_variants_listed_as_separate_products_are_joined():
    variants = [
        {
            "@type": "Product",
            "name": f"Trail Shoe {size}",
            "sku": f"S{size}",
            "size": size,
            "isVariantOf": {"@type": "ProductGroup", "productGroupID": "ts", "name": "Trail Shoe"},
            "offers": offer(price=size),
        }
        for size in (41, 42)
    ]
    product = read(page(*variants)).product
    assert [v.sku for v in product.variants] == ["S41", "S42"]
    assert (product.price, product.price_high) == (41.0, 42.0)


def test_aggregate_offer_range_and_currency_locale():
    data = {
        "@type": "Product",
        "name": "Trail Shoe",
        "offers": {"@type": "AggregateOffer", "lowPrice": "1.299,00", "highPrice": "1.899,00", "priceCurrency": "EUR", "offerCount": 4},
    }
    product = read(page(data, lang="de")).product
    assert (product.price, product.price_high, product.currency, product.list_price) == (1299.0, 1899.0, "EUR", None)


def test_rival_sellers_are_not_variants_and_member_or_unit_prices_are_skipped():
    offers = [
        {
            "@type": "Offer",
            "priceSpecification": [
                {"price": 2, "priceCurrency": "USD", "referenceQuantity": {"value": 1}},
                {"price": 40, "priceCurrency": "USD"},
                {"price": 30, "priceCurrency": "USD", "validForMemberTier": {"name": "gold"}},
            ],
        },
        {"@type": "Offer", "price": 45, "priceCurrency": "USD", "seller": {"name": "Other"}},
    ]
    product = read(page({"@type": "Product", "name": "Trail Shoe", "offers": offers})).product
    assert (product.price, product.price_high, product.variants) == (40.0, 45.0, [])


@pytest.mark.parametrize(
    "broken",
    [
        '<!-- {"@type":"Product","name":"Trail Shoe","offers":{"price":"5","priceCurrency":"USD"}} -->',
        '//<![CDATA[\n{"@type":"Product","name":"Trail Shoe","offers":{"price":"5","priceCurrency":"USD",},}\n//]]>',
        '{"@type":"http://schema.org/Product","name":"Trail\nShoe","offers":[{"price":"5","priceCurrency":"USD"}]};',
    ],
)
def test_malformed_json_ld_is_still_read(broken):
    assert read(page(broken)).product.price == 5.0


@pytest.mark.parametrize(
    "extra",
    [
        {"offers": offer(), "aggregateRating": {"ratingValue": 10**400, "reviewCount": 10**400}},
        {"offers": [offer(), offer(price=10**400)]},
        {"offers": offer(url="/\ud800"), "image": "https://img.example/\ud800.jpg", "hasVariant": [{"name": "a", "url": "/\ud801"}]},
        {"offers": offer(url="http://[x"), "url": "http://[x", "hasVariant": [{"name": "a", "url": "http://[x"}]},
    ],
)
def test_unusable_values_do_not_break_the_page(extra):
    other = {"@type": "Product", "name": "Sock", "url": "http://[y", "offers": offer()}
    out = read(page({"@type": "Product", "name": "Trail Shoe", **extra}, other), url=f"{URL}?variant=1")
    assert out.product.price == 89.9
    assert out.model_dump_json()


def test_product_after_a_very_large_listing_is_still_read():
    crowd = [{"@type": "Product", "name": f"Sock {n}", "image": [f"{n}-{i}.jpg" for i in range(300)], "offers": offer()} for n in range(400)]
    assert read(page({"@graph": [*crowd, {"@type": "Product", "name": "Trail Shoe", "offers": offer()}]})).product.name == "Trail Shoe"


@pytest.mark.parametrize(
    "body",
    [
        "<script>" + "var aaa = [1," * 200_000 + "</script>",
        "<script>" + "var aaa = JSON.parse(" * 150_000 + "</script>",
        "<script>" + 'self.__next_f.push([1,"1:[\\n"])' * 80_000 + "</script>",
        '<div itemscope itemtype="https://schema.org/Product"><b itemprop="sku">1</b>' + '<div itemprop="description">' * 1500 + "word " * 100_000,
    ],
)
def test_hostile_markup_is_read_in_bounded_time(body):
    started = time.process_time()
    read(page(body=body))
    assert time.process_time() - started < 5


def test_free_product_is_a_product():
    assert read(page({"@type": "Product", "name": "Trail Shoe", "offers": offer(price=0, availability=None)})).product.price == 0


def test_microdata_product():
    body = """<div itemscope itemtype="https://schema.org/Product"><span itemprop="name">Trail Shoe</span>
    <div itemprop="brand" itemscope itemtype="https://schema.org/Brand"><meta itemprop="name" content="Fjell"></div>
    <img itemprop="image" src="/m.jpg"><div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
    <span itemprop="price">1 299,50 kr</span><link itemprop="availability" href="http://schema.org/PreOrder"></div>
    <div itemprop="isRelatedTo" itemscope itemtype="https://schema.org/Product"><span itemprop="name">Sock</span></div></div>"""
    out = read(page(body=body, lang="sv"))
    product = out.product
    assert (product.name, product.brand, product.price, product.currency, product.availability) == ("Trail Shoe", "Fjell", 1299.5, "SEK", "preorder")
    assert product.images == ["https://shop.example.com/m.jpg"]
    assert out.sources["price"] == "microdata"


def test_opengraph_fills_gaps_and_is_named_as_source():
    head = """<meta property="og:type" content="product"><meta property="og:title" content="Trail Shoe"><meta property="og:image" content="https://cdn.example.com/og.jpg">
    <meta property="product:price:amount" content="120.00"><meta property="product:sale_price:amount" content="90.00"><meta property="product:price:currency" content="USD">"""
    out = read(page({"@type": "Product", "name": "Trail Shoe", "sku": "TS-1"}, head=head))
    assert (out.product.price, out.product.list_price, out.product.currency) == (90.0, 120.0, "USD")
    assert (out.sources["sku"], out.sources["price"], out.sources["images"]) == ("json_ld", "opengraph", "opengraph")


def test_embedded_state_price_unit_comes_from_the_visible_page():
    state = {
        "props": {
            "product": {"id": 1, "name": "Trail Shoe", "brand": "Fjell", "sku": "TS-1", "price": 8990, "currency": "EUR"},
            "related": [{"id": 2, "name": "Sock", "sku": "S", "brand": "x", "price": 5}],
        }
    }
    island = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(state)}</script>'
    out = read(page(body=f"<p>89,90 €</p>{island}", lang="de"))
    assert (out.product.price, out.product.currency, out.sources["price"]) == (89.9, "EUR", "embedded_state")
    unknown = read(page(body=island))
    assert unknown.product.price is None
    assert "cents" in unknown.warnings[0]


def test_embedded_state_in_assigned_global_and_streamed_rows():
    node = {"productId": "9", "title": "Trail Shoe", "brand": {"name": "Fjell"}, "images": ["/s.jpg"], "price": {"centAmount": 8990, "currencyCode": "EUR", "fractionDigits": 2}}
    assigned = f'<script>window.__STATE__ = {json.dumps({"a": None, "p": node})[:-1]}, "x": undefined}};</script>'
    assert read(page(body=assigned)).product.price == 89.9
    row = "7:" + json.dumps(["$", "div", None, {"product": node}]) + "\n"
    streamed = f"<script>self.__next_f.push([1,{json.dumps(row[:40])}])</script><script>self.__next_f.push([1,{json.dumps(row[40:])}])</script>"
    assert read(page(body=streamed)).product.price == 89.9


SHOPIFY = {
    "id": 1,
    "title": "Trail Shoe",
    "handle": "trail-shoe",
    "vendor": "Fjell",
    "description": "<p>Grippy</p>",
    "available": True,
    "options": [{"name": "Size", "position": 1}],
    "images": ["//cdn.shopify.com/s/1.jpg"],
    "variants": [
        {"id": 11, "title": "41", "option1": "41", "sku": "TS-41", "barcode": "4006381333931", "price": 8990, "compare_at_price": 12000, "available": True},
        {"id": 12, "title": "42", "option1": "42", "sku": "TS-42", "barcode": "123", "price": 9990, "compare_at_price": None, "available": False},
    ],
}
SHOPIFY_URL = "https://shop.example.com/collections/all/products/trail-shoe"
SHOPIFY_HEAD = '<script>Shopify.shop = "x.myshopify.com"; Shopify.currency = {"active":"EUR","rate":"1.0"};</script>'


def test_shopify_json_gives_variants_in_units():
    out = read(page(head=SHOPIFY_HEAD), url=SHOPIFY_URL, shopify=SHOPIFY)
    product = out.product
    assert (product.price, product.price_high, product.list_price, product.currency) == (89.9, 99.9, 120.0, "EUR")
    assert [(v.id, v.options, v.gtin, v.availability) for v in product.variants] == [
        ("11", {"Size": "41"}, "4006381333931", "in_stock"),
        ("12", {"Size": "42"}, None, "out_of_stock"),
    ]
    assert product.images == ["https://cdn.shopify.com/s/1.jpg"]
    assert set(out.sources.values()) == {"shopify"}
    chosen = read(page(head=SHOPIFY_HEAD), url=f"{SHOPIFY_URL}?variant=12", shopify=SHOPIFY).product
    assert (chosen.price, chosen.price_high, chosen.sku, chosen.availability) == (99.9, None, "TS-42", "out_of_stock")


def test_shopify_json_in_the_page_needs_no_request():
    island = f'<script type="application/json" data-product-json>{json.dumps(SHOPIFY)}</script>'
    assert read(page(head=SHOPIFY_HEAD, body=island), url=SHOPIFY_URL).sources["price"] == "shopify"


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (page({"@type": "Article", "headline": "Trail Shoe"}), "no product data"),
        (page({"@type": "ItemList", "itemListElement": [{"item": {"@type": "Product", "name": "A", "offers": offer()}}]}, title="Shoes"), "lists several"),
        (page(*({"@type": "Product", "name": n, "offers": offer()} for n in ("Red shoe", "Blue shoe")), title="Shoes"), "lists several"),
        (page({"@type": "Product", "name": "Trail Shoe", "aggregateRating": {"ratingValue": 4.8, "reviewCount": 10}}), "gives no price"),
        ("", "no product data"),
        ("<html><head></head></html>", "no product data"),
    ],
)
def test_other_pages_are_reported_as_not_products(html, reason):
    out = read(html)
    assert not out.is_product_page
    assert out.product is None
    assert out.sources == {}
    assert reason in out.reason


def test_page_product_is_chosen_over_other_products():
    related = [{"@type": "Product", "name": n, "offers": offer(price=1)} for n in ("Sock", "Lace")]
    assert read(page(*related, {"@type": "Product", "name": "Trail Shoe", "offers": offer()})).product.price == 89.9


def test_hostile_json_ld_stays_bounded_and_serialises():
    loop = {"@graph": [{"@id": "#a", "@type": "Product", "name": "Trail Shoe \ud800", "sku": "1", "additionalProperty": [{"@id": "#a"}] * 50, "hasVariant": [{"@id": "#a"}] * 50}]}
    out = read(page(loop, "[" * 5000, '{"@type":"Product","offers":"x","image":{"url":3},"brand":[[]]}'))
    assert out.product.sku == "1"
    assert out.model_dump_json()


class _Shop(LocalHandler):
    def do_GET(self):  # noqa: N802
        german = "localization=DE" in (self.headers.get("Cookie") or "") or (self.headers.get("Accept-Language") or "").startswith("de")
        market = {"title": "Cap", "vendor": "Fjell", "handle": "cap", "variants": [{"id": 1, "title": "Default Title", "price": 9000 if german else 5000}]}
        pages = {
            "/products/cap": (200, "text/html", page(title="Cap", head=SHOPIFY_HEAD.replace("EUR", "EUR" if german else "USD"), body="<p>word </p>" * 300)),
            "/products/cap.js": (200, "application/json", json.dumps(market)),
            "/lamp": (200, "text/html", page({"@type": "Product", "name": "Lamp", "sku": "1"}, title="Lamp", body="<p>word </p>" * 300)),
            "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private"),
            "/products/trail-shoe": (200, "text/html", page(head=SHOPIFY_HEAD, body="<p>word </p>" * 300)),
            "/products/trail-shoe.js": (200, "application/json", json.dumps(SHOPIFY)),
            "/about": (200, "text/html", page(title="About us", body="<p>We sell shoes. </p>" * 100)),
            "/busy": (503, "text/html", "<h1>Down</h1>"),
        }
        status, kind, body = pages.get(self.path, (404, "text/html", "<h1>Missing</h1>"))
        self.reply(body, status, kind)


@pytest.fixture
async def shop(serve, monkeypatch):
    monkeypatch.setattr(settings, "session_warming", False)
    monkeypatch.setattr("pawgrab.api.product.try_browser_pool", AsyncMock(return_value=None))
    yield serve(_Shop).base
    await close_sessions()


async def test_endpoint_reads_a_storefront(client, shop):
    resp = await client.post("/product", json={"url": f"{shop}/products/trail-shoe"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["is_product_page"] is True
    assert (body["product"]["price"], body["product"]["currency"], body["sources"]["price"]) == (89.9, "EUR", "shopify")


@pytest.mark.parametrize(
    ("extra", "price"), [({}, (50.0, "USD")), ({"cookies": {"localization": "DE"}}, (90.0, "EUR")), ({"headers": {"Accept-Language": "de-DE"}}, (90.0, "EUR"))]
)
async def test_endpoint_reads_the_storefront_in_the_market_of_the_page(client, shop, extra, price):
    product = (await client.post("/product", json={"url": f"{shop}/products/cap", **extra})).json()["product"]
    assert (product["price"], product["currency"]) == price


async def test_endpoint_renders_a_named_product_without_a_price(client, shop, monkeypatch):
    async def fetch(url, *, wait_for_js=None, browser_pool=None, **kwargs):
        if wait_for_js:
            html = page({"@type": "Product", "name": "Lamp", "sku": "1", "offers": offer()}, title="Lamp")
            return FetchResult(html=html, url=url, status_code=200, used_browser=True)
        return await fetch_page(url, wait_for_js=False, **kwargs)

    monkeypatch.setattr("pawgrab.api.product.try_browser_pool", AsyncMock(return_value=object()))
    monkeypatch.setattr("pawgrab.api.product.fetch_page", fetch)
    assert (await client.post("/product", json={"url": f"{shop}/lamp"})).json()["product"]["price"] == 89.9
    assert (await client.post("/product", json={"url": f"{shop}/lamp", "wait_for_js": False})).json()["product"]["price"] is None


async def test_endpoint_says_when_a_page_is_no_product_or_missing(client, shop):
    about, missing, private = await asyncio.gather(*(client.post("/product", json={"url": shop + path}) for path in ("/about", "/nope", "/private/x")))
    assert about.json() | {"url": ""} == {
        "success": True,
        "url": "",
        "is_product_page": False,
        "product": None,
        "sources": {},
        "reason": "The page has no product data",
        "warnings": [],
    }
    assert (missing.status_code, missing.json()["code"]) == (404, "resource_not_found")
    assert (private.status_code, private.json()["code"]) == (403, "robots_blocked")


async def test_endpoint_blocks_private_addresses(client):
    resp = await client.post("/product", json={"url": "http://169.254.169.254/latest"})
    assert (resp.status_code, resp.json()["code"]) == (400, "validation_error")
