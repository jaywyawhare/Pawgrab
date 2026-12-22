from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from html import escape, unescape
from typing import Literal

import structlog
from lxml import etree
from lxml import html as lxml_html
from readability import Document as ReadabilityDocument

from pawgrab.engine.content_regions import (
    ContentRegions,
    find_catalog_copy,
    find_prose_region,
    find_regions,
    find_titled_article,
    join_regions,
    restore_markup,
    select_article,
    select_listing,
    serialize_region,
    strip_hidden,
    word_counts,
)
from pawgrab.engine.filters import BM25ContentFilter, PruningContentFilter
from pawgrab.engine.links import make_absolute, page_base
from pawgrab.engine.mathml import has_math, normalize_math
from pawgrab.utils.text import element_text, make_soup, parse_html

logger = structlog.get_logger()

SelectorMatch = Literal["exact", "relaxed", "none"]


@dataclass(slots=True)
class CleanedContent:
    title: str
    content_html: str
    description: str = ""
    language: str = ""
    author: str = ""
    publish_date: str = ""
    selector_match: SelectorMatch | None = None


_TAG_RE = re.compile(r"<[^>]+>")
_BOILERPLATE_XPATHS = (
    "//script",
    "//style",
    "//noscript",
    "//svg",
    "//iframe",
    "//nav",
    "//header[not(ancestor::article) and not(ancestor::main) and not(ancestor::*[@role='main'])]",
    "//footer",
    "//aside",
    "//form",
    '//*[@role="navigation"]',
    '//*[@role="banner"]',
    '//*[@role="contentinfo"]',
    '//*[@role="complementary"]',
    '//*[@role="search"]',
    '//*[@role="dialog"]',
    '//*[@role="alertdialog"]',
)
_SEMANTIC_CONTENT_XPATHS = ("//article", "//main", '//*[@role="main"]')
_UNRENDERED_TAGS = ("script", "style", "noscript", "template")
_MIN_CONTENT_CHARS = 200

_NOISE_CLASS_RE = re.compile(
    r"\b(?<!no[-_])(?<!has[-_])(?<!with[-_])(?<!without[-_])(?:"
    r"sidebar"
    r"|cookie[-_](?:banner|bar|consent|notice|popup)"
    r"|newsletter[-_](?:signup|form)"
    r"|pagination|pager\b"
    r"|breadcrumbs?"
    r"|read[-_]more|more[-_]stories|also[-_]read|related[-_](?:posts|articles|stories|content)"
    r"|nav[-_](?:menu|bar|links?)|menu[-_](?:item|list|nav)"
    r"|comments?(?:[-_](?:list|section|area|wrap|respond|thread|box))?|disqus\w*"
    r"|share[-_](?:bar|buttons?|links?|tools?|widget|this|sheet|count)"
    r"|social[-_](?:share|links?|bar|icons?|nav|media)"
    r"|ad[-_](?:slot|unit|banner|container|wrapper|box)|advert(?:isement)?|sponsored"
    r"|modal|popup|lightbox|overlay"
    r"|related[-_](?:products?|items?|swatches?)"
    r"|(?:you[-_]|also[-_]?)?(?:may[-_])?also[-_](?:like|bought|viewed|purchased)"
    r"|recommend(?:ed|ations?)[-_]?(?:products?|items?|for[-_]you)?"
    r"|upsell|cross[-_]sell|(?:cross|up)[-_]selling"
    r"|recently[-_]viewed|recently[-_]browsed"
    r"|product[-_](?:carousel|slider|rail)"
    r"|(?:promo|marketing|hero)[-_](?:banner|bar|strip|tile|card)"
    r"|announcement[-_]?bar"
    r"|size[-_]?guide|trust[-_](?:badges?|pilot|seal)"
    r")\b",
    re.IGNORECASE,
)

_NOT_IN_CODE = etree.XPath("not(ancestor-or-self::pre or ancestor-or-self::code)")


def _drop(el) -> None:
    """Remove an element but keep the text after it."""
    if el.getparent() is not None:
        el.drop_tree()


def _visible_length(text: str) -> int:
    return len(" ".join(text.split()))


def _text_length(html: str) -> int:
    """Approximate length of the visible text in an HTML fragment."""
    if not html or not html.strip():
        return 0
    return len(_TAG_RE.sub("", html).strip())


def _normalized_html_length(html: str) -> int:
    return _visible_length(_TAG_RE.sub(" ", html))


def _link_text_length(el) -> int:
    return sum(len((a.text_content() or "").strip()) for a in el.iter("a"))


def _drop_tags(tree, *tags: str) -> None:
    for el in list(tree.iter(*tags)):
        _drop(el)


def _html_words(html: str) -> Counter[str]:
    return word_counts(unescape(_TAG_RE.sub(" ", html)))


def _content_score(html: str) -> float:
    """Visible text length discounted by link density, for ranking extraction candidates."""
    tl = _text_length(html)
    if tl <= 0:
        return 0.0
    root = _parse_or_none(html)
    density = min(_link_text_length(root) / tl, 1.0) if root is not None else 0.0
    return tl * (1.0 - 0.8 * density)


_JSONLD_BODY_KEYS = ("articleBody", "reviewBody", "description", "text")
_JSONLD_CONTENT_TYPES = frozenset(
    {
        "Article",
        "NewsArticle",
        "BlogPosting",
        "Report",
        "TechArticle",
        "Product",
        "Recipe",
        "QAPage",
        "Question",
    }
)


def _schema_types(node: dict) -> set[str]:
    declared = node.get("@type")
    return {name for name in (declared if isinstance(declared, list) else [declared]) if isinstance(name, str)}


def _iter_jsonld_objects(tree):
    """Yield JSON-LD objects from top-level items and graph members."""
    for script in tree.iter("script"):
        if script.get("type", "").strip().lower() != "application/ld+json" or not script.text:
            continue
        try:
            data = json.loads(script.text, strict=False)
        except (ValueError, RecursionError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(reversed(node))
            elif isinstance(node, dict):
                yield node
                if isinstance(node.get("@graph"), list):
                    stack.extend(reversed(node["@graph"]))


_MARKUP = re.compile(r"</(?:p|div|ul|ol|li|h[1-6]|strong|em|b|i|a|span)>|<br\s*/?>", re.I)


def _jsonld_content_html(objects: list[dict], *, keys: tuple[str, ...] = _JSONLD_BODY_KEYS, types: frozenset[str] = _JSONLD_CONTENT_TYPES) -> str:
    """Build an HTML content candidate from the longest JSON-LD body.
    @param keys tuple[str, ...] - properties that may hold the body
    @param types frozenset[str] - schema.org types to read
    @return str - HTML, or "" when the body is too short
    """
    best = ""
    for node in objects:
        if types.isdisjoint(_schema_types(node)):
            continue
        for key in keys:
            val = node.get(key)
            if isinstance(val, str) and len(val.strip()) > len(best):
                best = val.strip()
    if len(best) < _MIN_CONTENT_CHARS:
        return ""

    if keys != _JSONLD_BODY_KEYS or types != _JSONLD_CONTENT_TYPES or "<" not in best:
        best = unescape(best)
    if _MARKUP.search(best):
        root = parse_html(f"<div>{best}</div>")
        _drop_tags(root, *_UNRENDERED_TAGS)
        return serialize_region(root)
    paras = [p.strip() for p in re.split(r"\n{2,}|\r\n\r\n", best) if p.strip()]
    return "<div>" + "".join(f"<p>{escape(p)}</p>" for p in paras) + "</div>"


_WRAPPER_TAG_PREFIXES = ("//header", "//footer", "//aside", "//form")


def _strip_boilerplate(tree) -> None:
    """Remove boilerplate elements in place, except wrapper tags that hold most of the page text."""
    body = tree.xpath("//body")
    total = len((body[0] if body and tree.getparent() is None else tree).text_content() or "")
    for xpath in _BOILERPLATE_XPATHS:
        guarded = xpath.startswith(_WRAPPER_TAG_PREFIXES)
        for el in tree.xpath("." + xpath):
            if guarded and total and len(el.text_content() or "") > 0.6 * total:
                continue
            _drop(el)


def _strip_noise_by_class(tree) -> None:
    """Remove elements whose class or id marks them as page furniture, unless they hold much of the text."""
    body = tree.xpath("//body")
    total = len(body[0].text_content() or "") if body else 0
    limit = min(max(total * 0.4, 2000), total * 0.6)
    for el in list(tree.iter(etree.Element)):
        if el.tag in ("html", "body") or not any(_NOISE_CLASS_RE.search(el.get(name) or "") for name in ("class", "id")):
            continue
        if len(el.text_content() or "") <= limit and _NOT_IN_CODE(el):
            _drop(el)


_ICON_FONTS = etree.XPath("descendant::*[self::i or self::span][contains(@class, 'material-icons') or contains(@class, 'material-symbols')]")
_ICON_FONT_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+){1,3}$", re.I)


def _strip_icon_font_junk(tree) -> None:
    """Remove leaf elements whose words are mostly icon-font ligature names such as ``heart_outlined``."""
    block_ancestors = set()
    for el in reversed(list(tree.iter(etree.Element))):
        parent = el.getparent()
        if el.tag in {"p", "div", "section", "article", "li", "td"} or el in block_ancestors:
            block_ancestors.add(parent)
        if el in block_ancestors or el.tag in {"code", "pre", "script", "style"}:
            continue
        text = el.text_content() or ""
        words = text.split() if "_" in text else []
        if len(words) < 4:
            continue
        junky = sum(1 for w in words if _ICON_FONT_TOKEN_RE.match(w))
        if junky / len(words) > 0.6 and _NOT_IN_CODE(el):
            _drop(el)


def _serialize_body(tree) -> str:
    body = tree.xpath("//body")
    return lxml_html.tostring(body[0] if body else tree, encoding="unicode")


_CONFIG_VALUE_RE = re.compile(r"(?:https?://\S+|[\w./\\-]+\.(?:jpg|png|webp|gif|svg)\S*)")
_CAROUSEL_HEADING_RE = re.compile(
    r"^(?:people\s+who\s+viewed.*(?:also\s+)?viewed|you\s+may\s+(?:also\s+)?like|"
    r"customers?\s+also\s+(?:viewed|bought|shopped)|related\s+products?|"
    r"more\s+from\s+this\s+(?:collection|category)|recently\s+viewed)\b",
    re.I,
)


def _strip_commerce_furniture(tree) -> None:
    """Remove form controls, theme config values and recommendation carousels."""
    _drop_tags(tree, "select", "option", "datalist")
    for el in list(tree.iter("dt", "dd")):
        if _CONFIG_VALUE_RE.fullmatch((el.text_content() or "").strip()):
            _drop(el)

    for h in tree.iter("h1", "h2", "h3", "h4", "strong", "b", "span", "p"):
        if not _CAROUSEL_HEADING_RE.match((h.text_content() or "").strip()):
            continue
        node = h.getnext()
        hops = 0
        while node is not None and hops < 4:
            if node.tag in ("div", "ul", "ol", "section"):
                size = len(node.text_content() or "")
                if size > 200 and _link_text_length(node) / size > 0.35:
                    _drop(node)
                break
            node = node.getnext()
            hops += 1


_PRUNABLE_TAGS = frozenset({"div", "ul", "ol", "nav", "aside", "section", "header", "footer", "form", "p"})


_UI_CHROME_TAGS = frozenset({"a", "button", "span", "li", "p", "div", "small", "time", "label", "strong", "em", "b"})

_UI_CHROME_FULL_RE = re.compile(
    r"^(?:"
    r"add to (?:cart|bag|compare|wishlist|list|quote|favou?rites)"
    r"|quick\s*(?:view|shop|add|look)|buy(?: it)? now|shop now|pre-?order"
    r"|in stock|out of stock|low stock|sold out|view (?:details|more|all|product)"
    r"|load(?:ing)?(?: more)?\.{0,3}|show more|see (?:more|all|details)|read more"
    r"|try again|refresh|reset|clear(?: all| filters?)?|back(?: to top)?|top"
    r"|next|previous|prev|more|expand|collapse|reply|quote|report|share|save"
    r"|follow(?:ing)?|upvote|downvote|like|flag|edit|delete|subscribe"
    r"|sort by|filter|compare|wishlist|favou?rite"
    r"|click to expand|last seen|add to compare|quick view|view cart"
    r"|learn more|view (?:our|all) \w+|shop (?:all|now|by)|explore \w+"
    r"|customer reviews?|write a review|read reviews?|\d+ reviews?"
    r"|related products?|you may also like|recently viewed"
    r"|free shipping(?: [\w ]{0,20})?|satisfaction guaranteed"
    r")[\s:•·|>-]*$",
    re.I,
)

_UI_CHROME_PART_RE = re.compile(
    r"(?:"
    r"\b\d[\d,]* (?:posts?|replies|reviews?|badges?|followers?|points?|reputation|answers?|votes?)\b"
    r"|\b(?:bronze|silver|gold) badges?\b|\b\d+ (?:bronze|silver|gold)\b"
    r"|\bmember since\b|\bjoined \w+ ?\d*\b|\b(?:edited|answered|asked|posted|commented|updated) \w+ \d"
    r"|\b(?:regular|sale|original|list|starting|was) price\b|\byou may also like\b"
    r"|\bcustomers? also\b|\bfree (?:shipping|delivery)\b|\badd to cart\b|\bprice:?\s*\$"
    r")",
    re.I,
)


_INLINE_CHROME_TAGS = frozenset({"a", "span", "small", "time", "label", "strong", "em", "b"})
_IN_HEADING = etree.XPath("boolean(ancestor::h1 or ancestor::h2 or ancestor::h3 or ancestor::h4 or ancestor::h5 or ancestor::h6)")


def _is_mid_sentence(el) -> bool:
    """True when words sit directly beside an inline element."""
    previous = el.getprevious()
    before = previous.tail if previous is not None else el.getparent().text
    return bool(re.search(r"\w", f"{before or ''}{el.tail or ''}"))


def _without(doomed: list, root, html: str) -> str:
    """Serialize *root* after dropping *doomed*, or return *html* when too little text would remain."""
    for el in doomed:
        _drop(el)
    pruned = lxml_html.tostring(root, encoding="unicode")
    return pruned if _text_length(pruned) >= _MIN_CONTENT_CHARS else html


def _strip_ui_chrome(html: str) -> str:
    """Drop blocks of at most 8 words that are interface labels, unless too little content would remain."""
    root = _parse_or_none(html)
    if root is None:
        return html
    doomed = []
    for el in root.iter(etree.Element):
        if el is root or el.tag not in _UI_CHROME_TAGS:
            continue
        text = (el.text_content() or "").strip()
        if not text or len(text.split()) > 8:
            continue
        low = text.lower()
        if not (_UI_CHROME_FULL_RE.match(low) or _UI_CHROME_PART_RE.search(low)):
            continue
        if el.tag in _INLINE_CHROME_TAGS and (_is_mid_sentence(el) or _IN_HEADING(el)):
            continue
        if _NOT_IN_CODE(el) and next(el.iterdescendants("code", "pre"), None) is None:
            doomed.append(el)
    return _without(doomed, root, html)


def _collapse_duplicate_blocks(html: str, *, min_words: int = 15) -> str:
    """Drop repeated leaf blocks of at least *min_words* words, keeping the first."""
    root = _parse_or_none(html)
    if root is None:
        return html
    seen = set()
    doomed = []
    for el in root.iter("p", "li", "dd", "dt", "figcaption"):
        if next(el.iterdescendants("p", "div", "section", "article", "ul", "ol", "table"), None) is not None:
            continue
        norm = re.sub(r"\s+", " ", el.text_content() or "").strip().lower()
        if len(norm.split()) < min_words:
            continue
        if norm in seen:
            doomed.append(el)
        else:
            seen.add(norm)
    return _without(doomed, root, html)


def _prune_link_density(html: str, *, threshold: float = 0.5, min_text: int = 30) -> str:
    """Drop blocks that are mostly anchor text, unless that removes over half of the content."""
    root = _parse_or_none(html)
    if root is None:
        return html
    doomed = []
    for el in root.iter(etree.Element):
        if el is root or el.tag not in _PRUNABLE_TAGS:
            continue
        text = (el.text_content() or "").strip()
        if len(text) < min_text:
            continue
        if _link_text_length(el) / len(text) > threshold:
            doomed.append(el)
    pruned = _without(doomed, root, html)
    return pruned if _text_length(pruned) >= 0.5 * _text_length(html) else html


EXACT_TITLE = "pawgrab:title"
_TITLE_SEP_RE = re.compile(r"\s+[|\u2013\u2014·•\-]\s+")


def _clean_title(raw: str, *, site_name: str = "", heading: str = "") -> str:
    """Cut a title to the page heading, the part before a known site name, or its longest segment."""
    raw = " ".join((raw or "").split())
    separators = list(_TITLE_SEP_RE.finditer(raw))
    if not separators:
        return raw
    if heading and raw.startswith(heading) and any(sep.start() == len(heading) for sep in separators):
        return heading
    if raw == heading:
        return raw
    if site_name and raw[separators[-1].end() :].lower() == site_name.lower():
        trimmed = raw[: separators[-1].start()]
        return site_name if trimmed.lower() in ("home", "homepage", "welcome") else trimmed
    best = max(_TITLE_SEP_RE.split(raw), key=len).strip()
    return best if len(best) >= 10 else raw


_DATE_META_XPATHS = (
    '//meta[@property="article:published_time"]/@content',
    '//meta[@itemprop="datePublished"]/@content',
    '//meta[@name="datePublished"]/@content',
    '//meta[@name="date"]/@content',
    '//meta[@property="og:published_time"]/@content',
    "//time[@datetime]/@datetime",
    "//time[@pubdate]/@datetime",
)
_AUTHOR_META_XPATHS = (
    '//meta[@name="author"]/@content',
    '//meta[@property="article:author"]/@content',
    '//meta[@name="twitter:creator"]/@content',
    '//*[@itemprop="author"]//*[@itemprop="name"]/text()',
    '//*[@rel="author"]/text()',
    '//*[contains(concat(" ", normalize-space(@class), " "), " author ")]//text()',
)


def _first_xpath(tree, xpaths) -> str:
    for xp in xpaths:
        try:
            vals = tree.xpath(xp)
        except Exception:
            continue
        for v in vals:
            s = (v or "").strip()
            if s:
                return s[:300]
    return ""


def _extract_byline(tree, objects: list[dict]) -> tuple[str, str]:
    """Read author and publication date from structured data and bylines."""
    author = publish_date = ""
    for node in objects:
        if not publish_date:
            publish_date = str(node.get("datePublished") or node.get("dateCreated") or "").strip()
        if not author:
            value = node.get("author")
            if isinstance(value, list):
                value = next(iter(value), None)
            if isinstance(value, dict):
                value = value.get("name")
            if isinstance(value, str):
                author = value.strip()
        if author and publish_date:
            break
    if not publish_date:
        publish_date = _first_xpath(tree, _DATE_META_XPATHS)
    if not author:
        author = " ".join(_first_xpath(tree, _AUTHOR_META_XPATHS).split())
    return author[:300], publish_date[:100]


def _merge_sections(tree) -> str:
    """Concatenate the outermost article, section or main blocks, whichever kind the page has first."""
    for xpath in ("//article", "//section", "//main"):
        els = [el for el in tree.xpath(xpath) if not any(parent.tag == el.tag for parent in el.iterancestors())]
        blocks = [block for block in map(serialize_region, els) if _text_length(block) > 50]
        if blocks:
            return f"<div>{''.join(blocks)}</div>"
    return ""


_TEXT_PARENTS = frozenset({"p", "li", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "i", "b", "a", "blockquote"})


def _trafilatura_html(html: str, url: str, *, recall: bool = False, precision: bool = False, fast: bool = False) -> str:
    """Run prose extraction with article precision or general-page recall."""
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html,
            url=url or None,
            output_format="html",
            include_comments=recall,
            include_tables=True,
            include_links=True,
            include_formatting=True,
            favor_precision=precision,
            favor_recall=recall,
            fast=fast,
        )
        return _repair_trafilatura(extracted) if extracted else ""
    except Exception:
        return ""


def _repair_trafilatura(extracted: str) -> str:
    """Turn the ``<pre>`` trafilatura writes for inline code back into ``<code>``, and close empty tags."""
    root = etree.fromstring(extracted.encode(), etree.XMLParser(recover=True, huge_tree=True))
    if root is None:
        return extracted
    for pre in root.iter("pre"):
        parent = pre.getparent()
        if parent is not None and (parent.tag == "pre" or parent.tag in _TEXT_PARENTS and "\n" not in "".join(pre.itertext()).strip()):
            pre.tag = "code"
    return etree.tostring(root, encoding="unicode", method="html")


_PRODUCT_FURNITURE = re.compile(r"(?:^|[\s_])(?:customer reviews?|write a review|shipping and returns|enter your email|you may also like|recently viewed)\b", re.I)


def _extract_product(tree, regions: ContentRegions, objects: list[dict], general: str, *, product_group: bool) -> str:
    """Choose product copy or specifications when the general extraction includes store clutter."""
    details = _strip_ui_chrome(join_regions([el for el in regions.product_details if tree in el.iterancestors()]))
    copy = _strip_ui_chrome(join_regions([el for el in regions.product_copy if tree in el.iterancestors()]))
    general_text = _TAG_RE.sub(" ", general)
    detail_size, copy_size = map(_normalized_html_length, (details, copy))
    general_size = _visible_length(general_text)
    store_furniture = bool(_PRODUCT_FURNITURE.search(general_text))
    if copy_size >= _MIN_CONTENT_CHARS and ((store_furniture and general_size >= 3 * copy_size) or 0.5 * detail_size <= copy_size < 0.8 * detail_size):
        return copy
    metadata = _jsonld_content_html(objects, keys=("description",), types=frozenset({"Product"}))
    metadata_size = _normalized_html_length(metadata)
    abbreviated = general_size < 850
    verbose = general_size > 1.7 * metadata_size >= 1800
    if metadata and (abbreviated or verbose):
        declared = _html_words(metadata)
        extracted = word_counts(unescape(general_text))
        overlap = (declared & extracted).total()
        if (verbose and overlap >= 0.75 * declared.total()) or (abbreviated and (overlap < 0.25 * declared.total() or store_furniture)):
            return metadata
    detail_size, general_size = map(_text_length, (details, general))
    if detail_size >= max(_MIN_CONTENT_CHARS, 0.40 * general_size):
        return details
    return general if general_size >= _MIN_CONTENT_CHARS and not product_group else ""


def extract_content(
    html: str,
    url: str = "",
    *,
    excluded_tags: list[str] | None = None,
    excluded_selector: str | None = None,
    css_selector: str | None = None,
    word_count_threshold: int | None = None,
    content_filter: str | None = None,
    content_filter_query: str | None = None,
) -> CleanedContent:
    """Extract a page's main content and metadata.
    @param url str - page address, used to resolve relative links
    @param excluded_tags list[str] - elements removed before extraction
    @param excluded_selector str - CSS selector of elements removed before extraction
    @param css_selector str - return these elements instead of the detected main content
    @param word_count_threshold int - drop text blocks with fewer words
    @param content_filter str - "pruning" or "bm25"
    @param content_filter_query str - query for the bm25 filter
    """
    if not html or not html.strip():
        return CleanedContent(title="", content_html="")
    page = _parse_or_none(html)
    if page is not None and "material-" in html:
        for el in _ICON_FONTS(page):
            if len(name := el.text_content().split()) == 1:
                el[:] = []
                el.text = _ICON * len(name[0])
        html = lxml_html.tostring(page, encoding="unicode")
    if page is not None and has_math(html):
        normalize_math(page)
        for span in page.iter("span"):
            if span.get("class") == "math" and span.text:
                span.text = f"{_MATH_OPEN}{span.text}{_MATH_CLOSE}"
        html = lxml_html.tostring(page, encoding="unicode")
    metadata = _read_metadata(page) if page is not None else _Metadata()
    base_url = page_base(page, url) if page is not None else url
    selector_match: SelectorMatch | None = None
    if excluded_tags or excluded_selector or css_selector:
        html, selector_match = _apply_selectors(html, excluded_tags, excluded_selector, css_selector)
        page = _parse_or_none(html)
    content_html = ""
    if selector_match in ("exact", "relaxed") and page is not None:
        content_html = _selected_html(page)
    elif page is not None:
        content_html = _main_content(html, page, url, metadata.objects)
    content_html = content_html.replace(_MATH_OPEN, '<span class="math">').replace(_MATH_CLOSE, "</span>").replace(_ICON, "")
    if word_count_threshold and word_count_threshold > 0:
        content_html = _apply_word_count_threshold(content_html, word_count_threshold)
    if content_filter:
        content_html = _apply_content_filter(content_html, content_filter, content_filter_query)
    return CleanedContent(
        title=metadata.title.replace(_ICON, "").strip(),
        content_html=_absolute_links(content_html, base_url),
        description=metadata.description,
        language=metadata.language,
        author=metadata.author,
        publish_date=metadata.publish_date,
        selector_match=selector_match,
    )


_MATH_OPEN, _MATH_CLOSE = "\ue0f0", "\ue0f1"
_ICON = "\ue0f2"


@dataclass(slots=True)
class _Metadata:
    title: str = ""
    description: str = ""
    language: str = ""
    author: str = ""
    publish_date: str = ""
    objects: list[dict] = field(default_factory=list)


def _parse_or_none(html: str):
    try:
        return parse_html(html)
    except Exception:
        return None


def _read_metadata(tree) -> _Metadata:
    objects = list(_iter_jsonld_objects(tree))
    author, publish_date = _extract_byline(tree, objects)
    headings = tree.xpath("//h1")
    heading = " ".join(headings[0].text_content().split()) if len(headings) == 1 else ""
    raw_title = _first_xpath(tree, ('//meta[@property="og:title"]/@content', "//head//title/text()", "//title[not(ancestor::svg)]/text()"))
    title = _first_xpath(tree, (f'//meta[@name="{EXACT_TITLE}"]/@content',)) or _clean_title(
        raw_title, site_name=_first_xpath(tree, ('//meta[@property="og:site_name"]/@content',)), heading=heading
    )
    title = title or " ".join("".join(tree.xpath("//h1//text()")).split())
    return _Metadata(
        title=title.replace(_MATH_OPEN, "").replace(_MATH_CLOSE, ""),
        description=_first_xpath(tree, ('//meta[@name="description"]/@content', '//meta[@name="Description"]/@content', '//meta[@property="og:description"]/@content')),
        language=_first_xpath(tree, ("//html/@lang",)),
        author=author,
        publish_date=publish_date,
        objects=objects,
    )


def _selected_html(tree) -> str:
    """Body of a caller-selected page without the markup that never renders."""
    _drop_tags(tree, *_UNRENDERED_TAGS)
    visible = deepcopy(tree)
    strip_hidden(visible)
    return _serialize_body(visible if visible.text_content().strip() else tree)


def _absolute_links(html: str, base_url: str) -> str:
    """Resolve link and image addresses against the page address."""
    tree = _parse_or_none(html) if html else None
    if tree is None:
        return html
    make_absolute(tree, base_url)
    return lxml_html.tostring(tree, encoding="unicode")


def _article_content(html: str, tree, url: str, regions: ContentRegions, schema_types: set[str], objects: list[dict], main) -> str:
    """Body of a page marked up as an article, or "" when the result is too thin to trust."""
    article_html = _trafilatura_html(html, url, precision=True)
    raw_length = _normalized_html_length(article_html)
    main_length = _visible_length(main.text_content()) if main is not None else 0
    bodies = [body for body in regions.article_bodies if tree in body.iterancestors()]
    compact_selected = False
    if not bodies and raw_length > 1200:
        article = find_titled_article(tree)
        if article is not None and 180 <= len(article.text_content().strip()) < raw_length * 0.55:
            compact = _trafilatura_html(html, url, fast=True)
            if _MIN_CONTENT_CHARS <= _normalized_html_length(compact) < raw_length * 0.65:
                article_html = compact
                compact_selected = True
    article_html = select_article(bodies, article_html)
    article_length = _normalized_html_length(article_html)
    prose = 2600 <= article_length < main_length * 0.30 and len(parse_html(article_html).xpath("//p[string-length(normalize-space(.)) >= 120]")) >= 5
    modular = not bodies and not schema_types.intersection({"Article", "BlogPosting", "NewsArticle"})
    incomplete = main_length > 1600 and article_length < main_length * 0.30
    if article_length < 340 or (modular and not compact_selected and article_length < 1600) or incomplete:
        balanced = _trafilatura_html(html, url)
        balanced_length = _normalized_html_length(balanced)
        if balanced_length > 1.3 * article_length and (not prose or balanced_length >= 0.60 * main_length):
            article_html = balanced
            article_length = balanced_length
    if not bodies and article_length < 4000:
        declared_html = _jsonld_content_html(objects, keys=("articleBody",))
        if _normalized_html_length(declared_html) > max(800, 1.25 * article_length):
            declared = _html_words(declared_html)
            visible = word_counts(tree.text_content())
            if (declared & visible).total() >= 0.75 * declared.total():
                article_html = declared_html
                article_length = _normalized_html_length(article_html)
    if article_length >= _MIN_CONTENT_CHARS and (prose or main_length < 2200 or article_length >= 0.25 * main_length):
        return article_html
    return ""


def _main_content(html: str, tree, url: str, objects: list[dict]) -> str:
    """Pick the page's main content from the available extractors and clean it."""
    schema_types = {name for node in objects for name in _schema_types(node)}
    strip_hidden(tree)
    regions = find_regions(tree, schema_types)
    content_html = ""
    if not regions.article and len(regions.posts) >= 2 and len({" ".join(post.text_content().split()) for post in regions.posts}) >= 2:
        for post in regions.posts:
            _strip_boilerplate(post)
        posts = join_regions(regions.posts)
        if _text_length(posts) >= 80:
            content_html = posts

    _strip_boilerplate(tree)
    mains = tree.xpath("//main | //*[@role='main']")
    main = mains[0] if len(mains) == 1 else None
    if not content_html and regions.article and not tree.xpath('//meta[@name="citation_title"]'):
        content_html = _article_content(html, tree, url, regions, schema_types, objects, main)
    if not content_html and regions.product:
        content_html = _extract_product(tree, regions, objects, _trafilatura_html(html, url), product_group="ProductGroup" in schema_types)
    if not content_html and not regions.article and ("ItemList" in schema_types or regions.listings):
        catalog_copy = find_catalog_copy(tree)
        if catalog_copy is not None:
            content_html = serialize_region(catalog_copy)
    if not content_html:
        content_html = _general_content(html, tree, url, regions, objects, main)
    return _with_source_markup(tree, content_html)


_REWRITTEN = re.compile(r"\s*<html>\s*<body[^>]*>")
_MAX_NESTING = 150


def _too_deep(tree) -> bool:
    depth = 0
    for event, _ in etree.iterwalk(tree, events=("start", "end")):
        depth += 1 if event == "start" else -1
        if depth > _MAX_NESTING:
            return True
    return False


def _with_source_markup(tree, content_html: str) -> str:
    if _REWRITTEN.match(content_html) and not _too_deep(tree):
        try:
            return restore_markup(tree, content_html) or content_html
        except Exception:
            logger.warning("restore_markup_failed", exc_info=True)
    return content_html


def _attempt(step, *args):
    """Run one optional clean-up step, keeping the previous result if it fails on this page."""
    try:
        return step(*args)
    except Exception:
        logger.warning("cleanup_step_failed", step=step.__name__, exc_info=True)
        return args[0]


def _general_content(html: str, tree, url: str, regions: ContentRegions, objects: list[dict], main) -> str:
    """Return the best extractor's output, cleaned of leftover page furniture."""
    for strip in (_strip_noise_by_class, _strip_commerce_furniture, _strip_icon_font_junk):
        _attempt(strip, tree)
    candidates = [html for html in _extraction_candidates(html, tree, url, objects) if _text_length(html) >= _MIN_CONTENT_CHARS]
    content_html = max(candidates, key=_content_score, default="")
    if content_html:
        if main is not None and not regions.product:
            semantic = serialize_region(main)
            if _MIN_CONTENT_CHARS <= _text_length(semantic) < _text_length(content_html) and _content_score(semantic) >= 0.62 * _content_score(content_html):
                content_html = semantic
        if main is None and not regions.article and len(regions.listings) == 1:
            listing = select_listing(regions.listings)
            if listing is not None and listing.getparent() is not None:
                listing_html = serialize_region(listing)
                if _text_length(listing_html) >= 0.68 * _text_length(content_html):
                    content_html = listing_html
        if _text_length(content_html) < _text_length(_serialize_body(tree)) * 0.25:
            merged = _merge_sections(tree)
            if _text_length(merged) > 1.5 * _text_length(content_html):
                content_html = merged
    else:
        content_html = _merge_sections(tree)
        if _text_length(content_html) < _MIN_CONTENT_CHARS:
            content_html = _serialize_body(tree)

    prose_region = find_prose_region(tree) if main is None and not regions.article and not regions.product else None
    if prose_region is not None and _completes(prose_region, content_html):
        content_html = serialize_region(prose_region)
    else:
        content_html = _attempt(_prune_link_density, content_html)
    content_html = _attempt(_strip_ui_chrome, content_html)
    return _attempt(_collapse_duplicate_blocks, content_html)


def _extraction_candidates(html: str, tree, url: str, objects: list[dict]) -> Iterator[str]:
    """Yield main-content guesses from semantic tags, readability, trafilatura and structured data."""
    for xpath in _SEMANTIC_CONTENT_XPATHS:
        blocks = [serialize_region(el) for el in tree.xpath(xpath)]
        yield from blocks[:1]
        lengths = [_text_length(block) for block in blocks]
        if len(blocks) >= 3 and sum(lengths) and max(lengths) / sum(lengths) < 0.45:
            yield "<div>" + "".join(block for block, length in zip(blocks, lengths, strict=True) if length > 30) + "</div>"
    if _too_deep(tree):
        yield _serialize_body(tree)
    else:
        try:
            yield ReadabilityDocument(deepcopy(tree), url=url or None, retry_length=250).summary() or ""
        except Exception:
            logger.warning("readability_failed", url=url, exc_info=True)
    yield _trafilatura_html(html, url, recall=True)
    yield _jsonld_content_html(objects)


def _completes(region, content_html: str) -> bool:
    """True when *region* holds the extracted text plus a plausible amount the extractors missed."""
    extracted = _html_words(content_html)
    native = word_counts(region.text_content())
    return 1.15 * extracted.total() < native.total() <= 3.5 * extracted.total() and (extracted & native).total() >= 0.83 * extracted.total()


def selector_warning(css_selector: str | None, match: str | None) -> str | None:
    """Tell the caller when *css_selector* did not match as written."""
    if match == "relaxed":
        return f"css_selector '{css_selector}' matched nothing; a looser form of it was used instead"
    if match == "none":
        return f"css_selector '{css_selector}' matched nothing; the page's main content was returned instead"
    return None


def _apply_selectors(html: str, excluded_tags: list[str] | None, excluded_selector: str | None, css_selector: str | None) -> tuple[str, SelectorMatch | None]:
    """Remove excluded elements, then narrow to *css_selector*, reporting how it matched."""
    soup = make_soup(html)
    excluded = soup.find_all([tag.strip().lower() for tag in excluded_tags]) if excluded_tags else []
    if excluded_selector:
        excluded += soup.select(excluded_selector)
    for el in excluded:
        if el.parent is not None:
            el.decompose()
    if not css_selector:
        return str(soup), None
    for selector in (css_selector, *_relaxed_selectors(css_selector)):
        if matches := soup.select(selector):
            chosen = set(map(id, matches))
            outermost = [el for el in matches if not any(id(parent) in chosen for parent in el.parents)]
            return f"<html><body>{''.join(map(str, outermost))}</body></html>", "exact" if selector == css_selector else "relaxed"
    return str(soup), "none"


_PSEUDO_RE = re.compile(r"::?[a-zA-Z-]+(\([^)]*\))?")


def _relaxed_selectors(selector: str) -> list[str]:
    """Looser variants of *selector*: without pseudo-classes, then its classes and ids, then its tags."""
    compounds = re.split(r"[>+~\s]+", selector.strip())[::-1]
    candidates = [_PSEUDO_RE.sub("", selector).strip()]
    candidates += [name for compound in compounds for name in re.findall(r"[.#][A-Za-z0-9_-]+", compound)]
    tags = (re.match(r"[a-zA-Z][a-zA-Z0-9-]*", compound) for compound in compounds)
    candidates += [tag[0] for tag in tags if tag and tag[0] not in ("html", "body")]
    return [candidate for candidate in dict.fromkeys(candidates) if candidate and candidate != selector]


def _apply_word_count_threshold(html: str, threshold: int) -> str:
    soup = make_soup(html)
    for el in soup.find_all(["p", "li", "div"]):
        if el.parent is None or el.find(["p", "li", "div", "section", "article", "table", "pre"]) or el.find_parent(["table", "pre"]):
            continue
        if 0 < len(element_text(el).split()) < threshold:
            el.decompose()
    return str(soup)


def _apply_content_filter(html: str, filter_type: str, query: str | None) -> str:
    if filter_type == "pruning":
        return PruningContentFilter().filter_html(html)
    if filter_type == "bm25" and query:
        return BM25ContentFilter(query).filter_html(html)
    return html
