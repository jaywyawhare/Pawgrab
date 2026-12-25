from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field
from functools import cached_property
from urllib.parse import parse_qs, urlsplit

from pawgrab.engine.cleaner import _schema_types
from pawgrab.engine.converter import html_to_text
from pawgrab.engine.links import absolute_url, image_source, page_base
from pawgrab.engine.price import Price, amounts_in, currency_code, parse_price
from pawgrab.engine.product_state import load_json, page_state, walk_dicts
from pawgrab.models.product import Product
from pawgrab.utils.text import inline_text, parse_document, tokenize, visible_text

SOURCES = ("shopify", "json_ld", "microdata", "embedded_state", "opengraph")
_MAX_VARIANTS = 250
_MAX_IMAGES = 50
_MAX_TEXT = 10_000
_MAX_DEPTH = 8
_MAX_RESOLVED = 100_000
_MAX_TITLE = 1_000
_MAX_MARKUP = 200_000

_PRODUCT_TYPES = frozenset({"Product", "ProductGroup", "IndividualProduct", "ProductModel", "SomeProducts", "Vehicle", "Car", "Motorcycle"})
_PRICED_TYPES = frozenset({"Book", "SoftwareApplication", "MobileApplication", "WebApplication", "VideoGame"})
_LISTING_TYPES = frozenset({"ItemList", "OfferCatalog", "Review", "BreadcrumbList", "SearchResultsPage"})
_RELATED_KEYS = frozenset({"isRelatedTo", "isSimilarTo", "isAccessoryOrSparePartFor", "isConsumableFor", "review", "reviews", "itemListElement", "itemReviewed", "relatedLink"})
_GTIN_KEYS = ("gtin13", "gtin", "gtin14", "gtin12", "gtin8", "isbn", "ean", "upc", "barcode")
_VARIANT_AXES = ("color", "size", "material", "pattern", "suggestedAge", "suggestedGender")

_AVAILABILITY = (
    ("back_?order", "backorder"),
    ("pre_?(?:order|sale)", "preorder"),
    ("made_?to_?order", "made_to_order"),
    ("discontinued", "discontinued"),
    ("reserved", "reserved"),
    ("sold_?out|out_?of_?stock|^oos$|unavailable|not_available|no_stock", "out_of_stock"),
    ("limited|low_?stock", "limited"),
    ("in_?store_?only", "in_store_only"),
    ("in_?stock|online_?only|^available|for_order", "in_stock"),
)

_NAME_KEYS = ("name", "title", "productName", "displayName", "product_name")
_STATE_ID_KEYS = ("sku", "productId", "product_id", "productID", "handle", "slug", "gtin", "ean", "upc", "barcode", "partNumber", "itemId", "id")
_STATE_PRICE_KEYS = ("salePrice", "sale_price", "currentPrice", "current_price", "finalPrice", "final_price", "price", "priceRange", "prices", "pricing", "offers")
_STATE_LIST_KEYS = ("listPrice", "list_price", "originalPrice", "original_price", "regularPrice", "regular_price", "compareAtPrice", "compare_at_price", "wasPrice", "msrp", "rrp")
_MONEY_KEYS = ("current", "sale", "final", "minVariantPrice", "min", "amount", "value", "price", "regular")
_CURRENCY_KEYS = ("currencyCode", "currency", "currency_code", "currencyIsoCode", "priceCurrency", "currencyISO")

_SHOPIFY_PAGE = re.compile(r"cdn\.shopify\.com|Shopify\.shop\b|/cdn/shop/")
_SHOPIFY_CURRENCY = re.compile(r"Shopify\.currency\s*=\s*\{\s*\"active\"\s*:\s*\"([A-Z]{3})\"")


@dataclass
class Page:
    html: str
    url: str
    warnings: list[str] = field(default_factory=list)

    @cached_property
    def tree(self):
        return parse_document(self.html)

    @cached_property
    def base(self) -> str:
        return page_base(self.tree, self.url)

    @cached_property
    def meta(self) -> dict[str, list[str]]:
        """Contents of the page's meta tags by lowercase name."""
        found: dict[str, list[str]] = {}
        for el in self.tree.iter("meta"):
            name, content = (el.get("property") or el.get("name") or "").strip().lower(), (el.get("content") or "").strip()
            if name and content:
                found.setdefault(name, []).append(content)
        return found

    @cached_property
    def locale(self) -> str | None:
        """Language tag of the page, with the country of its domain when the tag has none."""
        declared = (self.tree.get("lang") or "").strip() or next(iter(self.meta.get("og:locale", [])), "") or self.meta.get("language", [""])[0]
        country = (urlsplit(self.url).hostname or "").rsplit(".", 1)[-1]
        if declared and len(re.split(r"[-_]", declared)) == 1 and len(country) == 2 and country not in ("io", "co", "ai", "me", "tv"):
            return f"{declared}-{country}"
        return declared or None

    @cached_property
    def titles(self) -> list[list[str]]:
        """Tokens of the headings and titles that name the page."""
        texts = [inline_text(el) for el in self.tree.iter("h1")][:10] + [inline_text(el) for el in self.tree.iter("title")][:1]
        return [tokens for text in texts + self.meta.get("og:title", []) if (tokens := tokenize(text[:_MAX_TITLE]))]

    @cached_property
    def shown_amounts(self) -> set[float]:
        """Every number the page shows a reader, read as a price."""
        return amounts_in(visible_text(self.html)[:500_000], self.locale)

    def names(self, name: str) -> bool:
        """Whether a heading or title of the page contains a product name, or the reverse."""
        tokens = tokenize(name[:_MAX_TITLE])
        phrase = f" {' '.join(tokens)} "
        return bool(tokens) and any(phrase in f" {' '.join(title)} " or (len(title) > 1 and f" {' '.join(title)} " in phrase) for title in self.titles)

    def is_at(self, url: object) -> bool:
        """Whether an address is this page, ignoring the query."""
        if not isinstance(url, str) or not url.strip():
            return False
        try:
            here, there = urlsplit(self.url), urlsplit(absolute_url(url, self.base))
        except ValueError:
            return False
        path = here.path.rstrip("/")
        return bool(path) and path == there.path.rstrip("/") and here.hostname == there.hostname


def _items(value: object) -> list:
    return value if isinstance(value, list) else [] if value is None else [value]


def _dicts(value: object) -> list[dict]:
    return [item for item in _items(value) if isinstance(item, dict)]


def _clean(text: str) -> str:
    """Text without the lone surrogates that JSON escapes can smuggle in and UTF-8 cannot carry."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _text(value: object, depth: int = 0) -> str | None:
    """Plain text of a scalar, a named thing or the first of a list."""
    if depth > _MAX_DEPTH:
        return None
    if isinstance(value, list):
        return next((text for item in value if (text := _text(item, depth + 1))), None)
    if isinstance(value, dict):
        return _text(value.get("name") or value.get("@value") or value.get("title"), depth + 1)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = _clean(str(value))[:_MAX_MARKUP]
    if "<" in text or "&" in text:
        text = html_to_text(f"<div>{_unescape_tags(text)}</div>") if re.search(r"</?\w|&\w+;|&#", text) else text
    return text.strip()[:_MAX_TEXT] or None


def _unescape_tags(text: str) -> str:
    """Undo one level of escaping when markup itself was escaped."""
    return text.replace("&lt;", "<").replace("&gt;", ">") if "&lt;" in text else text


def _pick(node: dict, keys: tuple[str, ...]) -> object:
    return next((node[key] for key in keys if node.get(key) not in (None, "", [], {})), None)


def _gtin(*values: object) -> str | None:
    """The first value that is a GTIN, EAN, UPC or ISBN-13 with a correct check digit."""
    for value in values:
        digits = re.sub(r"[\s-]", "", _text(value) or "")
        if len(digits) in (8, 12, 13, 14) and digits.isascii() and digits.isdigit() and int(digits):
            total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(reversed(digits)))
            if total % 10 == 0:
                return digits
    return None


def _availability(value: object) -> str | None:
    """Stock state from a schema.org address, a feed value, free text or a flag."""
    if isinstance(value, bool):
        return "in_stock" if value else "out_of_stock"
    text = value.get("@id") if isinstance(value, dict) else _text(value)
    if not text:
        return None
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(text)[:100].rstrip("/").rsplit("/", 1)[-1])
    text = re.sub(r"[\s-]+", "_", text.strip()).lower()
    return next((state for pattern, state in _AVAILABILITY if re.search(pattern, text)), None)


def _number(value: object, *, count: bool = False) -> float | None:
    """A rating, tolerating a decimal comma, or a count, tolerating grouped thousands."""
    if isinstance(value, str):
        value = value.strip()
        match = re.match(r"\d+(?:[.,]\d+)*", value)
        if not match:
            return None
        digits = match[0]
        value = re.sub(r"[.,]", "", digits) if count and re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", digits) else digits.replace(",", ".")
        value = value if value.count(".") <= 1 else None
    if isinstance(value, bool) or value is None or not isinstance(value, (str, int, float)):
        return None
    if isinstance(value, int) and abs(value) > 10**15:
        return None
    number = float(value)
    return number if math.isfinite(number) and 0 <= number <= 1e15 else None


def _rating(node: object) -> dict:
    """Rating, scale and review count of an AggregateRating, unless nobody has rated yet."""
    node = next(iter(_dicts(node)), {})
    rating, best = _number(_pick(node, ("ratingValue",))), _number(_pick(node, ("bestRating",)))
    count = _number(_pick(node, ("reviewCount", "ratingCount")), count=True)
    if not rating or count == 0 or rating > (best or 100):
        return {"review_count": 0} if count == 0 else {}
    return {"rating": round(rating, 3), "best_rating": best, "review_count": int(count) if count is not None else None}


def _images(value: object, page: Page) -> list[str]:
    """Absolute, distinct image addresses from strings, image objects and lists of them."""
    found: dict[str, None] = {}
    for item in _items(value)[: _MAX_IMAGES * 2]:
        if isinstance(item, dict):
            item = _pick(item, ("contentUrl", "url", "src", "originalSrc", "@id"))
            item = item[0] if isinstance(item, list) and item else item
        if isinstance(item, str) and item.strip() and not item.startswith("data:"):
            url = _clean(absolute_url(item, page.base))
            if url.startswith(("http://", "https://")):
                found[url] = None
    return list(found)[:_MAX_IMAGES]


def _apply_prices(facts: dict, prices: list[Price], list_price: Price | None) -> None:
    """Set the price fields from every current price found, leaving out other currencies."""
    if not prices:
        return
    currency = prices[0].currency
    amounts = [p.amount for p in prices if p.currency == currency]
    low, high = min(amounts), max(amounts)
    facts.update(price=low, currency=currency, price_high=high if high > low else None)
    if list_price and list_price.amount > low and list_price.currency in (None, currency):
        facts["list_price"] = list_price.amount


def _best_stock(offers: list[dict]) -> str | None:
    """Stock of a product sold through several offers: in stock when any of them is."""
    states = [offer["availability"] for offer in offers if offer.get("availability")]
    return "in_stock" if "in_stock" in states else next(iter(states), None)


def _finish_variants(facts: dict, variants: list[dict], chosen: dict | None) -> None:
    """Attach variants, and fill the product's own price and stock from the chosen one or from all of them."""
    facts["variants"] = variants[:_MAX_VARIANTS]
    if chosen:
        facts["price_high"] = None
        for key in ("price", "currency", "list_price", "availability", "sku", "gtin"):
            facts[key] = chosen.get(key) or facts.get(key)
        return
    if facts.get("price") is None:
        prices = [v for v in variants if v.get("price") is not None]
        cheapest = min(prices, key=lambda v: v["price"], default={})
        _apply_prices(facts, [Price(v["price"], v.get("currency")) for v in prices], None)
        facts["list_price"] = cheapest.get("list_price")
    if not facts.get("availability"):
        facts["availability"] = _best_stock(variants)


def _spec_prices(offer: dict, page: Page, currency: str | None) -> tuple[Price | None, Price | None]:
    """Current and list price in an offer's price specifications, skipping unit, volume and member prices."""
    current = listed = None
    for spec in _dicts(offer.get("priceSpecification")):
        if spec.get("referenceQuantity") or spec.get("validForMemberTier") or "DeliveryChargeSpecification" in _schema_types(spec):
            continue
        price = parse_price(_first(spec.get("price")), currency=currency_code(_text(spec.get("priceCurrency"))) or currency, locale=page.locale)
        if price and re.search(r"ListPrice|Strikethrough|SRP|MSRP|RegularPrice", str(spec.get("priceType"))):
            listed = listed or price
        elif price:
            current = current or price
    return current, listed


def _first(value: object) -> object:
    return value[0] if isinstance(value, list) and value else value


def _offer(offer: dict, page: Page) -> dict:
    """Price, list price and stock of one offer."""
    declared = _text(offer.get("priceCurrency"))
    currency = currency_code(declared, page.locale) if declared else None
    spec_price, listed = _spec_prices(offer, page, currency)
    prices = [parse_price(_first(offer.get(key)), currency=currency, locale=page.locale) for key in ("price", "lowPrice", "highPrice")]
    current = [p for p in (prices[:1] if prices[0] else prices[1:]) if p and p.amount > 0] or ([spec_price] if spec_price else [p for p in prices if p])
    facts: dict = {"availability": _availability(_first(offer.get("availability")))}
    _apply_prices(facts, current, listed)
    return facts


def _identifiers(node: dict) -> dict:
    return {"sku": _text(node.get("sku")), "mpn": _text(node.get("mpn")), "gtin": _gtin(*(node.get(key) for key in _GTIN_KEYS), node.get("sku"))}


def _options(node: dict) -> dict[str, str]:
    """Option values of a schema.org variant."""
    options = {axis: text for axis in _VARIANT_AXES if (text := _text(node.get(axis)))}
    for extra in _dicts(node.get("additionalProperty"))[:20]:
        if (name := _text(extra.get("name"))) and (value := _text(extra.get("value"))):
            options[name] = value
    return options


def _is_selected(node: dict, page: Page) -> bool:
    """Whether the page address, query included, asks for this variant or offer."""
    query = urlsplit(page.url).query
    if not query:
        return False
    if (wanted := parse_qs(query).get("variant")) and str(node.get("id") or node.get("@id") or "").rsplit("/", 1)[-1].split("#")[0] == wanted[0]:
        return True
    url = _first(node.get("url"))
    if not page.is_at(url):
        return False
    here, there = parse_qs(query), parse_qs(urlsplit(absolute_url(url, page.base)).query)
    return bool(there) and there.items() <= here.items()


def _schema_variant(node: dict, page: Page) -> dict:
    offers = _dicts(node.get("offers"))
    prices = _offer(offers[0], page) if offers else {}
    return {
        "name": _text(node.get("name")),
        **_identifiers(node),
        **{key: prices.get(key) for key in ("price", "list_price", "currency", "availability")},
        "options": _options(node),
        "image": next(iter(_images(node.get("image"), page)), None),
        "url": _clean(absolute_url(url, page.base)) if isinstance(url := _first(node.get("url")) or (offers[0].get("url") if offers else None), str) else None,
    }


def _offers_as_variants(offers: list[dict]) -> list[dict]:
    """Offers that each describe another variant, as product nodes; none when they are rival sellers."""
    nodes = []
    for offer in offers:
        item = next(iter(_dicts(offer.get("itemOffered"))), {})
        nodes.append({"offers": [offer], **{key: offer[key] for key in ("name", "sku", "mpn", "url", "image", *_GTIN_KEYS) if offer.get(key)}, **item})
    labels = [str(node.get("sku") or node.get("name") or node.get("url") or "") for node in nodes]
    return nodes if len(nodes) > 1 and all(labels) and len(set(labels)) == len(labels) else []


def _schema_facts(node: dict, page: Page) -> dict:
    """Product fields from a schema.org product node, whichever syntax it came in."""
    parent = next(iter(_dicts(node.get("isVariantOf"))), {})
    offers = _dicts(node.get("offers"))
    nested = [o for offer in offers for o in _dicts(offer.get("offers"))]
    facts = {
        "name": _text(node.get("name")) or _text(parent.get("name")),
        "brand": _text(node.get("brand")) or _text(parent.get("brand")) or _text(node.get("manufacturer")),
        "description": _text(node.get("description")) or _text(parent.get("description")),
        **_identifiers(node),
        **(_rating(node.get("aggregateRating")) or _rating(parent.get("aggregateRating"))),
        "images": _images(node.get("image"), page) or _images(parent.get("image"), page),
    }
    read = [_offer(offer, page) for offer in offers or nested]
    priced = [offer for offer in read if offer.get("price") is not None]
    priced = [offer for offer in priced if offer["currency"] == priced[0]["currency"]]
    if priced:
        best = min(priced, key=lambda offer: offer["price"])
        highs = [Price(offer.get("price_high") or offer["price"], offer["currency"]) for offer in priced]
        _apply_prices(facts, [Price(best["price"], best["currency"]), *highs], Price(best["list_price"], best["currency"]) if best.get("list_price") else None)
    facts["availability"] = _best_stock(read)
    members = [v for v in _dicts(node.get("hasVariant") or parent.get("hasVariant")) if v.get("name") or v.get("sku") or v.get("offers")]
    members = members or _offers_as_variants(nested if len(offers) == 1 else offers)
    if members:
        variants = [_schema_variant(member, page) for member in members[:_MAX_VARIANTS]]
        chosen = next((v for v, m in zip(variants, members, strict=False) if _is_selected({**m, "url": v["url"]}, page)), None)
        _finish_variants(facts, variants, chosen)
    return facts


def _is_product(node: dict) -> bool:
    types = {name.rsplit("/", 1)[-1].rsplit(":", 1)[-1] for name in _schema_types(node)}
    return bool(types & _PRODUCT_TYPES) or bool(types & _PRICED_TYPES and node.get("offers"))


def _is_listing(node: dict) -> bool:
    return bool({name.rsplit("/", 1)[-1] for name in _schema_types(node)} & _LISTING_TYPES)


def _group_key(node: dict) -> str | None:
    """Identifier of the variant group a product node belongs to or describes."""
    parent = _first(node.get("isVariantOf"))
    parent = parent if isinstance(parent, dict) else {}
    group = _text(node.get("inProductGroupWithID")) or _text(node.get("productGroupID")) or _text(parent.get("productGroupID"))
    return group or (parent.get("@id") if isinstance(parent.get("@id"), str) else None)


def _dedupe(products: list[dict]) -> list[dict]:
    """Join repeated descriptions of one product, and separately listed variants of one group, into single nodes."""
    groups: dict[str, list[dict]] = {}
    for node in products:
        group = _group_key(node)
        key = f"group {group}" if group else " ".join(tokenize(_text(node.get("name")) or "")) or f"node {len(groups)}"
        groups.setdefault(key, []).append(node)
    merged = []
    for nodes in groups.values():
        lone = [node for node in nodes if "ProductGroup" not in _schema_types(node) and not node.get("hasVariant")]
        joined: dict = {}
        for node in sorted(nodes, key=lambda n: n in lone):
            joined.update({k: v for k, v in node.items() if v not in (None, "", [], {}, False) and k not in joined})
        if len(lone) > 1 and _group_key(lone[0]):
            joined.pop("offers", None)
            joined.setdefault("hasVariant", lone[:_MAX_VARIANTS])
        merged.append(joined)
    return merged


def _choose(products: list[dict], page: Page) -> tuple[dict | None, bool]:
    """The product the page is about, and whether the page lists several instead."""
    products = _dedupe(products)
    if len(products) <= 1:
        return (products[0] if products else None), False

    def score(node: dict) -> int:
        urls = [node.get("url"), node.get("@id"), *(offer.get("url") for offer in _dicts(node.get("offers")))]
        return 4 * any(page.is_at(_first(url)) for url in urls) + 3 * page.names(_text(node.get("name")) or "") + 2 * bool(node.get("_main"))

    ranked = sorted(products, key=score, reverse=True)
    if score(ranked[0]) == 0 or score(ranked[0]) == score(ranked[1]):
        return None, True
    return ranked[0], False


def _json_ld_products(page: Page) -> tuple[list[dict], bool]:
    """Product nodes in the page's JSON-LD with references resolved, and whether it describes a listing."""
    roots = [load_json(script.text) for script in page.tree.iter("script") if "ld+json" in (script.get("type") or "").lower() and script.text]
    known: dict[str, dict] = {}
    for node in walk_dicts([root for root in roots if isinstance(root, (dict, list))]):
        if isinstance(ref := node.get("@id"), str) and len(node) > len(known.get(ref, {})):
            known[ref] = node

    budget = _MAX_RESOLVED

    def resolve(value: object, depth: int = 0) -> object:
        nonlocal budget
        budget -= 1
        if depth > _MAX_DEPTH or budget < 0:
            return None
        if isinstance(value, list):
            return [resolve(item, depth + 1) for item in value[:1000]]
        if not isinstance(value, dict):
            return value
        if isinstance(ref := value.get("@id"), str) and set(value) <= {"@id", "@type"} and len(known.get(ref, {})) > len(value):
            value = known[ref]
        return {key: item if key in _RELATED_KEYS else resolve(item, depth + 1) for key, item in value.items()}

    products: list[dict] = []
    listing = False
    pending: deque[tuple[object, bool, int]] = deque((root, False, 0) for root in roots)
    while pending:
        value, is_main, depth = pending.popleft()
        if isinstance(value, list):
            pending.extend((item, is_main, depth) for item in value[:1000])
        elif not isinstance(value, dict) or depth > _MAX_DEPTH:
            continue
        elif _is_product(value):
            if len(products) < 500:
                node = resolve(value)
                products.append({**(node if budget >= 0 else value), "_main": is_main})
        elif _is_listing(value):
            listing = listing or not {"Review", "BreadcrumbList"} & _schema_types(value)
        else:
            pending.extend((item, key == "mainEntity", depth + 1) for key, item in value.items() if key not in _RELATED_KEYS and isinstance(item, (dict, list)))
    return products, listing


def _property_value(el) -> object:
    """The value a microdata property element carries."""
    if (content := el.get("content")) is not None:
        return content
    if el.tag == "img":
        return image_source(el)
    for name in ("href", "src", "data", "datetime", "value"):
        if el.get(name):
            return el.get(name)
    return inline_text(el)


def _microdata_item(scope, depth: int = 0) -> dict:
    """A microdata item as a JSON-LD shaped node."""
    item: dict = {"@type": [name.rsplit("/", 1)[-1] for name in (scope.get("itemtype") or "").split()]}
    if depth > _MAX_DEPTH:
        return item
    stack = [(el, 0) for el in reversed(scope)]
    while stack:
        el, nesting = stack.pop()
        if not isinstance(el.tag, str):
            continue
        is_scope = el.get("itemscope") is not None
        names = (el.get("itemprop") or "").split() if nesting <= _MAX_DEPTH else []
        for name in names[:_MAX_DEPTH]:
            item.setdefault(name, []).append(_microdata_item(el, depth + 1) if is_scope else _property_value(el))
        if not is_scope:
            stack.extend((child, nesting + bool(names)) for child in reversed(el))
    return {key: value[0] if key != "@type" and len(value) == 1 else value for key, value in item.items()}


def _microdata_products(page: Page) -> list[dict]:
    """Product items marked up with microdata, outside listings and other products."""
    products = []
    for scope in page.tree.xpath("//*[@itemscope and contains(@itemtype, 'schema.org/')]")[:2000]:
        types = {name.rsplit("/", 1)[-1] for name in scope.get("itemtype").split()}
        if not types & _PRODUCT_TYPES or set((scope.get("itemprop") or "").split()) & _RELATED_KEYS:
            continue
        if any("schema.org/" in (a.get("itemtype") or "") and re.search(r"/(?:Product|ProductGroup|ItemList|OfferCatalog)\b", a.get("itemtype")) for a in scope.iterancestors()):
            continue
        products.append(_microdata_item(scope))
        if len(products) >= 500:
            break
    return products


def _opengraph(page: Page) -> dict | None:
    """Product fields in the page's social meta tags, or None when they do not describe a product."""

    def get(*names: str) -> str | None:
        return next((page.meta[name][0] for name in names if name in page.meta), None)

    amount = get("product:sale_price:amount", "product:price:amount", "og:price:amount", "product:price")
    if amount is None and not (get("og:type") or "").lower().removeprefix("og:").startswith("product"):
        return None
    declared = get("product:sale_price:currency", "product:price:currency", "og:price:currency")
    currency = currency_code(declared, page.locale) if declared else None
    price = parse_price(amount, currency=currency, locale=page.locale)
    listed = parse_price(get("product:original_price:amount", "og:price:standard_amount", "product:price:amount"), currency=currency, locale=page.locale)
    facts = {
        "name": _text(get("og:title", "twitter:title")),
        "brand": _text(get("product:brand", "og:brand")),
        "description": _text(get("og:description", "description")),
        "availability": _availability(get("product:availability", "og:availability")),
        "sku": _text(get("product:retailer_item_id", "product:retailer_part_no")),
        "gtin": _gtin(get("product:gtin", "product:ean", "product:upc", "product:isbn")),
        "mpn": _text(get("product:mfr_part_no")),
        "images": _images(page.meta.get("og:image:secure_url") or page.meta.get("og:image"), page),
    }
    if price and price.amount > 0:
        _apply_prices(facts, [price], listed)
    return facts


def _state_money(value: object, page: Page, currency: str | None, key: str = "") -> Price | None:
    """A price in page state, whose unit is only trusted when the data or the visible page settles it."""
    for _ in range(4):
        value = _first(value)
        if not isinstance(value, dict):
            break
        currency = currency_code(_text(_pick(value, _CURRENCY_KEYS)), page.locale) or currency
        if isinstance(cents := value.get("centAmount"), int):
            digits = value.get("fractionDigits")
            price = parse_price(cents, currency=currency)
            return price._replace(amount=price.amount / 10 ** (digits if isinstance(digits, int) and 0 <= digits <= 4 else 2)) if price and price.amount else None
        key = next((k for k in _MONEY_KEYS if value.get(k) not in (None, "", [], {})), "")
        value = value.get(key)
    if isinstance(value, dict):
        return None
    price = parse_price(value, currency=currency, locale=page.locale)
    if price is None or price.amount <= 0:
        return None
    if re.search(r"cents$|minor", key, re.I):
        return price._replace(amount=price.amount / 100)
    if isinstance(value, int):
        if price.amount in page.shown_amounts:
            return price
        if price.amount / 100 in page.shown_amounts:
            return price._replace(amount=price.amount / 100)
        page.warnings.append("A price in the page's embedded data was left out: the page does not show whether it is in cents")
        return None
    return price


def _state_facts(node: dict, page: Page) -> dict:
    currency = currency_code(_text(_pick(node, _CURRENCY_KEYS)), page.locale)
    rating = node.get("aggregateRating") or node.get("rating") or node.get("reviewSummary")
    stock = next(
        (node[key] for key in ("availability", "availabilityStatus", "stockStatus", "stock_status", "inStock", "in_stock", "available", "availableForSale") if key in node), None
    )
    facts = {
        "name": _text(_pick(node, _NAME_KEYS)),
        "brand": _text(_pick(node, ("brand", "brandName", "vendor", "manufacturer"))),
        "description": _text(_pick(node, ("description", "longDescription", "shortDescription", "descriptionHtml"))),
        "availability": _availability(stock) if isinstance(stock, (str, bool)) else None,
        "sku": _text(_pick(node, ("sku", "skuId", "partNumber"))),
        "mpn": _text(node.get("mpn")),
        "gtin": _gtin(*(node.get(key) for key in _GTIN_KEYS)),
        "images": _images(_pick(node, ("images", "image", "imageUrls", "gallery", "media")), page),
        **(_rating(rating) if isinstance(rating, dict) else {}),
    }
    current = next((price for key in _STATE_PRICE_KEYS if (price := _state_money(node.get(key), page, currency, key))), None)
    cents = next((k for k in node if re.fullmatch(r"(?:sale|current|final)?_?price_?(?:in_?)?cents", k, re.I)), None)
    current = current or (_state_money(node[cents], page, currency, "cents") if cents else None)
    listed = next((price for key in _STATE_LIST_KEYS if (price := _state_money(node.get(key), page, currency, key))), None)
    if current:
        _apply_prices(facts, [current], listed)
    return facts


def _state_product(states: list[object], page: Page) -> dict | None:
    """The richest object in page state that has a product's fields and the page's own title."""
    best, best_score = None, 0
    for node in walk_dicts(states):
        name = _pick(node, _NAME_KEYS)
        if not isinstance(name, str) or len(name) > 500 or not _pick(node, _STATE_ID_KEYS):
            continue
        if not any(node.get(key) for key in _STATE_PRICE_KEYS) and not any(re.search(r"price", key, re.I) for key in node):
            continue
        described = ("brand", "vendor", "description", "images", "image", "variants", "gtin", "sku", "availability", "inStock")
        score = sum(bool(node.get(key)) for key in described)
        if score > best_score and page.names(name):
            best, best_score = node, score
    return _state_facts(best, page) if best_score >= 2 else None


def shopify_handle(page_html: str, url: str) -> str | None:
    """Path of a Shopify product without its collection, or None on any other page."""
    match = re.search(r"^(/[a-z]{2}(?:-[a-z]{2})?)?/(?:.*/)?products/([^/]+)/?$", urlsplit(url).path, re.I)
    return f"{match[1] or ''}/products/{match[2]}" if match and _SHOPIFY_PAGE.search(page_html) else None


def _shopify_money(value: object, currency: str | None) -> Price | None:
    """A Shopify amount: whole numbers are cents in every currency, text is in units."""
    price = parse_price(value, currency=currency)
    if price is None:
        return None
    return price._replace(amount=price.amount / 100) if isinstance(value, int) else price


def _shopify_facts(data: dict, page: Page) -> dict:
    """Product fields from a Shopify storefront product object."""
    active = _SHOPIFY_CURRENCY.search(page.html)
    declared = active[1] if active else next(iter(page.meta.get("og:price:currency", []) + page.meta.get("product:price:currency", [])), None)
    currency = currency_code(declared)
    labels = [_text(option) or "" for option in _items(data.get("options"))]
    rows = _dicts(data.get("variants"))[:_MAX_VARIANTS]
    here = page.url.split("?")[0]
    variants = []
    for row in rows:
        price, listed = _shopify_money(row.get("price"), currency), _shopify_money(row.get("compare_at_price"), currency)
        values = [_text(row.get(f"option{n}")) for n in (1, 2, 3)]
        variants.append(
            {
                "id": _text(row.get("id")),
                "name": _text(row.get("title")) if row.get("title") != "Default Title" else None,
                "sku": _text(row.get("sku")),
                "gtin": _gtin(row.get("barcode")),
                "price": price.amount if price else None,
                "list_price": listed.amount if price and listed and listed.amount > price.amount else None,
                "currency": currency,
                "availability": _availability(row["available"]) if isinstance(row.get("available"), bool) else None,
                "options": {label: value for label, value in zip(labels, values, strict=False) if label and value and value != "Default Title"},
                "image": next(iter(_images(row.get("featured_image"), page)), None),
                "url": f"{here}?variant={_text(row.get('id'))}",
            }
        )
    facts = {
        "name": _text(data.get("title")),
        "brand": _text(data.get("vendor")),
        "description": _text(data.get("description") or data.get("body_html")),
        "availability": _availability(data["available"]) if isinstance(data.get("available"), bool) else None,
        "images": _images(data.get("images"), page),
    }
    chosen = next((v for v, row in zip(variants, rows, strict=False) if _is_selected({"id": row.get("id")}, page)), None)
    _finish_variants(facts, variants, chosen or (variants[0] if len(variants) == 1 else None))
    if len(variants) == 1 and not variants[0]["options"]:
        facts["variants"] = []
    return facts


def _is_shopify_product(node: dict) -> bool:
    return isinstance(node.get("variants"), list) and bool(node["variants"]) and "vendor" in node and "title" in node and "handle" in node


def _merge(found: dict[str, dict]) -> tuple[dict, dict[str, str]]:
    """Combine what the sources say, best source first, and record which one gave each field."""
    merged: dict = {}
    sources: dict[str, str] = {}

    def take(source: str, keys: tuple[str, ...]) -> None:
        for key in keys:
            value = found[source].get(key)
            if value not in (None, "", []) and key not in merged:
                merged[key], sources[key] = value, source

    order = [source for source in SOURCES if source in found]
    for source in order:
        if "price" not in merged and found[source].get("price") is not None:
            take(source, ("price", "price_high", "list_price", "currency"))
        if "review_count" not in merged:
            take(source, ("rating", "best_rating", "review_count"))
        take(source, ("name", "brand", "description", "availability", "sku", "gtin", "mpn", "images", "variants"))
    for source in order:
        if found[source].get("price") is not None and found[source].get("price") == merged.get("price"):
            take(source, ("currency", "list_price"))
    return merged, sources


_NO_DATA = "The page has no product data"
_LISTING = "The page lists several products instead of describing one"
_THIN = "The page names a product but gives no price, stock, identifier or variants for it"


def read_product(html: str, url: str, *, shopify: dict | None = None) -> dict:
    """Read the product a page is about, as the fields of a ProductResponse.
    @param shopify dict - the storefront's own JSON for this product, when it was fetched
    """
    if not html.strip():
        return {"is_product_page": False, "reason": _NO_DATA, "warnings": []}
    page = Page(html, url)
    json_ld, listing = _json_ld_products(page)
    found: dict[str, dict] = {}
    for source, products in (("json_ld", json_ld), ("microdata", _microdata_products(page))):
        node, several = _choose(products, page)
        listing = listing or several
        if node:
            found[source] = _schema_facts(node, page)
    states = page_state(page.tree)
    handle = shopify_handle(html, url)
    if handle and shopify is None:
        slug = handle.rsplit("/", 1)[-1]
        shopify = next((node for node in walk_dicts(states) if _is_shopify_product(node) and node["handle"] == slug), None)
    if shopify and _is_shopify_product(shopify):
        found["shopify"] = _shopify_facts(shopify, page)
    elif not (listing and not found) and (state := _state_product(states, page)):
        found["embedded_state"] = state
    if social := _opengraph(page):
        found["opengraph"] = social
    merged, sources = _merge(found)
    warnings = list(dict.fromkeys(page.warnings)) if "price" not in merged else []
    if not merged.get("name"):
        return {"is_product_page": False, "reason": _LISTING if listing else _NO_DATA, "warnings": warnings}
    if listing and set(found) <= {"opengraph"} and "price" not in merged:
        return {"is_product_page": False, "reason": _LISTING, "warnings": warnings}
    if "price" not in merged and not any(merged.get(key) for key in ("availability", "sku", "gtin", "mpn", "variants")):
        return {"is_product_page": False, "reason": _THIN, "warnings": warnings}
    if merged.get("price") is not None and not merged.get("currency"):
        warnings.append("The page does not state a currency")
    return {"is_product_page": True, "product": Product(**merged), "sources": sources, "warnings": warnings}
