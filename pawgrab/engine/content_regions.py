from __future__ import annotations

import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from lxml import etree
from lxml import html as lxml_html
from lxml.html import HtmlElement

from pawgrab.engine.markdown import HEADING_TAGS
from pawgrab.utils.text import parse_html

_ARTICLE_BODY = re.compile(
    r"(?:^|\s)(?:(?:article|entry|post)[-_]*(?:body|content|text)|e-content)(?:\s|$)",
    re.I,
)
_REGIONAL_BODY = re.compile(r"(?:^|\s)[a-z\d-]+__body(?:\s|$)", re.I)
_DISCUSSION_BODY = re.compile(
    r"(?:^|\s)(?:cooked|postcell|answercell|(?:post|message|comment|reply)[-_]*(?:body|content|text)|"
    r"comment-body-content|topic-post-content|usertext-body)(?:\s|$)",
    re.I,
)
_PRODUCT_BODY = re.compile(
    r"(?:^|\s)(?:product[-_]*(?:(?:single|short|info|information|details)[-_]+)?(?:description|details|specifications|features|text)|"
    r"specifications)(?:\s|$)",
    re.I,
)
_PRODUCT_COPY = re.compile(r"(?:^|\s)(?:product[-_]*(?:short[-_]?)?(?:description|specifications|features)|specifications)(?:\s|$)", re.I)
_CATALOG_COPY = etree.XPath("//*[self::section or self::div][contains(concat(' ', normalize-space(@class), ' '), ' seo-text ')]")
_RESULTS = re.compile(
    r"(?:^|\s)(?:products?[-_]+(?:grid|list)|search[-_]+results|results[-_]+(?:grid|list)|"
    r"items?[-_]+(?:grid|list|cards)|listings[-_]+(?:grid|list))(?:\s|$)",
    re.I,
)
_ARTICLE_META = etree.XPath('boolean(//meta[@property="og:type" and @content="article"] | //meta[@property="article:published_time"])')
_PUBLISHED = etree.XPath('boolean(//meta[@property="article:published_time"] | //meta[@itemprop="datePublished"])')
_ARTICLE_TYPES = {"Article", "BlogPosting", "NewsArticle", "ReportageNewsArticle"}
_DOCUMENT_TYPES = {"TechArticle", "APIReference", "ScholarlyArticle"}
_DISCUSSION_TYPES = {"DiscussionForumPosting", "QAPage", "Question"}
_PRODUCT_META = etree.XPath('boolean(//meta[@property="og:type" and @content="product"]) or count(//*[contains(concat(" ", @itemtype, " "), "/Product ")]) = 1')
_EXPLICITLY_HIDDEN = etree.XPath('//*[@hidden or contains(@style, "display")] | //template')
_DISPLAY_NONE = re.compile(r"(?:^|;)\s*display\s*:\s*none(?:\s*!important)?\s*(?:;|$)", re.I)
_TAGGED = etree.XPath(
    "//*[self::div or self::section or self::article or self::td or self::p or self::blockquote or self::ul or self::ol][@class or @id or @itemprop or @slot or @data-role]"
)
_WORDS = re.compile(r"\w+")
_PROSE_CONTAINERS = {"article", "div", "main", "section"}
_PROSE_BLOCKS = {"p", "pre", "blockquote"}
_BYLINE = re.compile(
    r"(?:^|\s)(?:byline|(?:article|entry|post)[-_]+(?:byline|meta|metadata)|"
    r"author[-_]+(?:box|bio|info)|(?:related|recommended)[-_]+(?:content|articles|posts|stories))(?:\s|$)",
    re.I,
)


@dataclass(slots=True)
class ContentRegions:
    article: bool
    product: bool
    article_bodies: list[HtmlElement]
    posts: list[HtmlElement]
    product_details: list[HtmlElement]
    product_copy: list[HtmlElement]
    listings: list[HtmlElement]


def _outermost(nodes: list[HtmlElement]) -> list[HtmlElement]:
    selected = set(nodes)
    return [node for node in nodes if selected.isdisjoint(node.iterancestors())]


def _signature(el: HtmlElement) -> str:
    return f"{el.get('class', '')} {el.get('id', '')}"


def _text_children(el: HtmlElement) -> list[HtmlElement]:
    return [child for child in el if isinstance(child.tag, str) and len(child.text_content().strip()) >= 15]


def strip_hidden(tree: HtmlElement) -> None:
    """Remove non-rendered subtrees while keeping their following text."""
    for el in _EXPLICITLY_HIDDEN(tree):
        if el.getparent() is not None and el.get("role") != "tabpanel" and (el.tag == "template" or "hidden" in el.attrib or _DISPLAY_NONE.search(el.get("style", ""))):
            el.drop_tree()


def find_regions(tree: HtmlElement, schema_types: set[str]) -> ContentRegions:
    """Find body, post, and product-detail regions identified by HTML or schema metadata."""
    article_schema = bool(schema_types & _ARTICLE_TYPES)
    product = not schema_types & {"CollectionPage", "SearchResultsPage"} and not article_schema and (bool(schema_types & {"Product", "ProductGroup"}) or _PRODUCT_META(tree))
    discussion = bool(schema_types & _DISCUSSION_TYPES)
    bodies = []
    posts = []
    regional_bodies = []
    post_bodies = []
    details = []
    product_copy = []
    listings = []
    for el in _TAGGED(tree):
        signature = _signature(el)
        prop = el.get("itemprop", "").split()
        has_body_marker = bool(_ARTICLE_BODY.search(signature))
        if "articleBody" in prop or has_body_marker:
            bodies.append(el)
        elif _REGIONAL_BODY.search(signature):
            regional_bodies.append(el)
        if (
            _DISCUSSION_BODY.search(signature)
            or el.get("slot") == "text-body"
            or el.get("data-role", "").lower() in {"commentcontent", "postcontent", "messagecontent"}
            or (discussion and "text" in prop)
        ):
            posts.append(el)
            if not has_body_marker or el.get("data-role") or el.get("slot"):
                post_bodies.append(el)
        if product and ("description" in prop or _PRODUCT_BODY.search(signature)):
            details.append(el)
        if product and ("description" in prop or _PRODUCT_COPY.search(signature)):
            product_copy.append(el)
        if _RESULTS.search(signature):
            listings.append(el)
    article = article_schema or (_ARTICLE_META(tree) and (bool(bodies) or bool(tree.xpath("//article")) or (_PUBLISHED(tree) and not schema_types and len(tree.xpath("//p")) >= 4)))
    if not discussion and (len(post_bodies) < 2 or not set(bodies).issubset(posts)):
        posts = []
    return ContentRegions(
        article and not product and not schema_types & _DOCUMENT_TYPES,
        product,
        _outermost(bodies or regional_bodies),
        _outermost(posts),
        _outermost(details),
        _outermost(product_copy),
        _outermost(listings),
    )


def word_counts(text: str) -> Counter[str]:
    return Counter(_WORDS.findall(text.lower()))


def find_titled_article(tree: HtmlElement) -> HtmlElement | None:
    """Find the only article element that contains the primary heading."""
    articles = tree.xpath(".//article[.//h1]")
    return articles[0] if len(articles) == 1 else None


def find_catalog_copy(tree: HtmlElement) -> HtmlElement | None:
    """Find a substantial editorial description accompanying a catalog."""
    sections = _outermost(_CATALOG_COPY(tree))
    if len(sections) != 1:
        return None
    section = sections[0]
    if len(section.xpath(".//p[string-length(normalize-space(.)) >= 100]")) >= 3:
        return section
    return None


def find_prose_region(tree: HtmlElement) -> HtmlElement | None:
    """Find the subtree that concentrates the page's substantial prose blocks."""
    body = tree.find("body")
    if body is None:
        return None
    stats: dict[HtmlElement, tuple[int, int, int]] = {}
    for node in reversed(list(body.iter(etree.Element))):
        children = [stats[child] for child in node if child in stats]
        chars = len((node.text or "").strip()) + sum(row[0] for row in children)
        chars += sum(len((child.tail or "").strip()) for child in node)
        linked = chars if node.tag == "a" else sum(row[1] for row in children)
        prose = sum(row[2] for row in children)
        if node.tag in _PROSE_BLOCKS and chars >= 65:
            prose = max(prose, chars - linked)
        stats[node] = (chars, linked, prose)
    if stats[body][2] < 400:
        return None
    node = body
    while True:
        child = max((child for child in node if child.tag in _PROSE_CONTAINERS), key=lambda child: stats[child][2], default=None)
        if child is None or stats[child][2] < 0.75 * stats[node][2]:
            break
        node = child
    chars, linked, prose = stats[node]
    if node is not body and chars >= 500 and prose >= 0.25 * chars and linked < 0.35 * chars:
        return node
    return None


def select_listing(regions: list[HtmlElement]) -> HtmlElement | None:
    """Find a marked results container with multiple text-bearing records."""
    groups = []
    for region in regions:
        rows = _text_children(region)
        while len(rows) == 1:
            rows = _text_children(rows[0])
        if len(rows) >= 4 and sum(bool(row.xpath("self::a[@href] | .//a[@href]")) for row in rows) >= 0.75 * len(rows):
            groups.append((len(rows), region))
    return max(groups, key=lambda group: group[0], default=(0, None))[1]


def serialize_region(el: HtmlElement) -> str:
    return lxml_html.tostring(el, encoding="unicode", with_tail=False)


def join_regions(nodes: list[HtmlElement]) -> str:
    return "<div>" + "".join(map(serialize_region, nodes)) + "</div>" if nodes else ""


def select_article(bodies: list[HtmlElement], extracted_html: str) -> str:
    """Prefer a source article body when it contains most of the extracted prose."""
    bodies = [el for el in bodies if len(el.text_content().strip()) >= 120]
    if not bodies:
        return extracted_html
    extracted = word_counts(parse_html(extracted_html).text_content()) if extracted_html else Counter()
    extracted_words = extracted.total()
    explicit = [body for body in bodies if "articleBody" in body.get("itemprop", "").split()]
    candidates = [[body] for body in (explicit or bodies)]
    siblings = {}
    for body in explicit or bodies:
        article = next(body.iterancestors("article"), None)
        if article is not None:
            siblings.setdefault(article, []).append(body)
        for el in body.xpath(".//*[@class or @id]"):
            if _BYLINE.search(_signature(el)):
                el.drop_tree()
    candidates.extend(group for group in siblings.values() if 1 < len(group) <= 4)
    best = extracted_html
    best_score = 0.0
    for nodes in candidates:
        native = Counter(word for node in nodes for word in _WORDS.findall(node.text_content().lower()))
        native_words = native.total()
        overlap = (native & extracted).total()
        if native_words < 20:
            continue
        recovery = bool(explicit or _REGIONAL_BODY.search(_signature(nodes[0])))
        limit = 3.8 if len(nodes) > 1 else (1.75 if recovery else 1.5)
        if len(nodes) == 1 and not explicit and native_words > 1.12 * max(extracted_words, 60):
            prose: Counter[str] = Counter()
            for paragraph in nodes[0].xpath(".//p[not(ancestor::blockquote)] | .//blockquote"):
                text = paragraph.text_content().strip()
                if len(text) < 80 or sum(len(link.text_content()) for link in paragraph.iter("a")) >= 0.35 * len(text):
                    continue
                words = word_counts(text)
                if (words - extracted).total() >= 8:
                    prose.update(words)
            if (prose - extracted).total() < 0.60 * (native_words - overlap):
                continue
        if overlap >= 0.88 * extracted_words and native_words <= limit * max(extracted_words, 60):
            score = overlap + 0.18 * native_words
        elif overlap >= 0.78 * extracted_words and overlap >= 0.93 * native_words:
            score = overlap
        elif len(explicit) == 1 and extracted_words < 70 and len(nodes[0].xpath(".//p")) >= 2:
            score = 1
        else:
            continue
        if score > best_score:
            best, best_score = join_regions(nodes), score
    return best


_BLOCKS = (
    "p",
    "div",
    "section",
    "article",
    "main",
    "ul",
    "ol",
    "li",
    "dl",
    "dt",
    "dd",
    "table",
    "tr",
    "td",
    "th",
    "blockquote",
    "pre",
    "figure",
    "figcaption",
    *HEADING_TAGS,
)
_STRUCTURES = ("table", "pre", "ul", "ol", "dl", "h2", "h3", "h4", "h5", "h6")
_MAX_RESTORE_CHARS = 300_000


def _squash(text: str) -> str:
    return "".join(_WORDS.findall(text))


def _enclosing(node: HtmlElement, target: str) -> HtmlElement:
    """Deepest descendant that still holds every sample of *target* its parent holds."""
    samples = [target[at : at + 25] for at in range(0, len(target), max(1, len(target) // 40))]

    def held(el: HtmlElement) -> int:
        text = _squash(el.text_content())
        return sum(sample in text for sample in samples)

    count = held(node)
    while (inner := next((child for child in node if child.tag in _PROSE_CONTAINERS and held(child) >= count), None)) is not None:
        node = inner
    return node


def _overlooked(body: HtmlElement, kept: list[HtmlElement]) -> set[HtmlElement]:
    """Tables, lists, code and headings the extractor lost from the middle of a run of kept siblings."""
    holding = set(kept)
    for node in kept:
        for parent in node.iterancestors():
            if parent in holding:
                break
            holding.add(parent)

    def beside_kept(node: HtmlElement, step: str) -> bool:
        sibling = getattr(node, step)()
        while sibling is not None and (not isinstance(sibling.tag, str) or sibling.tag in _STRUCTURES or not sibling.text_content().strip()):
            if sibling in holding:
                return True
            sibling = getattr(sibling, step)()
        return sibling in holding

    found = set()
    for node in body.iterdescendants(*_STRUCTURES):
        size = len(node.text_content())
        if node.tag == "table":
            wanted = next(node.iterdescendants("table"), None) is None
        else:
            wanted = size and sum(len(link.text_content()) for link in node.iterdescendants("a")) < 0.5 * size
        if wanted and (node in holding or (node.getparent() in holding and beside_kept(node, "getprevious") and beside_kept(node, "getnext"))):
            found.add(node)
    return found


def restore_markup(tree: HtmlElement, extracted_html: str) -> str:
    """Rebuild an extractor's output from the source DOM.
    @param extracted_html str - output that lost code languages, spans, numbering or images
    @return str - source markup, or "" when the two do not line up
    """
    target = _squash(parse_html(extracted_html).text_content())
    if not target or len(target) > _MAX_RESTORE_CHARS:
        return ""
    body = tree.find(".//body")
    body = deepcopy(_enclosing(tree if body is None else body, target))
    source = _squash(body.text_content())
    cursor = matched = 0

    def take(key: str) -> bool:
        """Consume *key* if the extracted text continues with it."""
        nonlocal cursor, matched
        at = target.find(key, cursor, len(target) if len(key) >= 30 else cursor + len(key) + 60)
        if at < 0 or (at > cursor + 600 and source.count(key) > target.count(key)):
            return False
        matched += len(key)
        cursor = at + len(key)
        return True

    def take_most(key: str) -> bool:
        """Consume a paragraph the extractor kept with a phrase missing from its start or middle."""
        nonlocal cursor, matched
        ending = key[-30:]
        at = target.find(ending, cursor, cursor + len(key) + 200) if len(key) >= 60 else -1
        if at < 0:
            return False
        matched += min(at + len(ending) - cursor, len(key))
        cursor = at + len(ending)
        return True

    kept: list[HtmlElement] = []
    blanked: list[tuple[HtmlElement, str]] = []
    doomed: list[HtmlElement] = []
    pictures: list[HtmlElement] = []
    stack: list[tuple[HtmlElement, str]] = [(body, "node")]
    while stack:
        node, part = stack.pop()
        if part != "node":
            key = _squash(getattr(node, part) or "")
            if key and not take(key):
                blanked.append((node, part))
            continue
        key = _squash(node.text_content())
        started = matched > 0
        if not key:
            (pictures if node.tag == "img" or node.find(".//img") is not None else doomed).append(node)
        elif take(key):
            kept.append(node)
            if not started:
                doomed += pictures
            pictures = []
        elif next(node.iterdescendants(*_BLOCKS), None) is not None:
            for child in reversed(node):
                stack.append((child, "tail"))
                if isinstance(child.tag, str):
                    stack.append((child, "node"))
            stack.append((node, "text"))
        elif take_most(key):
            kept.append(node)
        else:
            doomed.append(node)
    if matched < 0.99 * len(target):
        return ""
    rescued = _overlooked(body, kept)
    for node, part in blanked:
        if rescued.isdisjoint((node, *node.iterancestors())):
            setattr(node, part, None)
    for node in doomed + pictures:
        if node.getparent() is not None and rescued.isdisjoint((node, *node.iterancestors())):
            node.drop_tree()
    if len(_squash(body.text_content())) > 1.03 * len(target) + sum(len(_squash(node.text_content())) for node in rescued):
        return ""
    body.tag = "div"
    body.attrib.clear()
    return serialize_region(body)
