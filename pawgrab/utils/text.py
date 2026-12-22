import re
from functools import partial

from bs4 import BeautifulSoup, CData, NavigableString, Tag
from bs4.builder._lxml import LXMLTreeBuilder
from lxml import etree
from lxml import html as lxml_html

_XML_DECL = re.compile(r"^[\s\ufeff]*<\?xml[^>]*\?>", re.I)
_UNSPACED = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
_WORD_CHAR = rf"[^\W_{_UNSPACED}]"
_TOKEN = re.compile(rf"[{_UNSPACED}]|{_WORD_CHAR}+")
_INLINE = frozenset("a abbr b bdi bdo cite code data del dfn em font i img ins kbd mark q ruby s samp small span strong sub sup time tt u var wbr".split())


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokens; Chinese and Japanese text yields one per character."""
    return _TOKEN.findall(text.lower())


def term_pattern(terms: set[str]) -> re.Pattern[str]:
    """Pattern that finds, in lowercase text, the tokens of tokenize that are in *terms*."""

    def whole(term: str) -> str:
        if re.fullmatch(f"[{_UNSPACED}]", term):
            return term
        return rf"{term}(?<!{_WORD_CHAR}{term})(?!{_WORD_CHAR})"

    return re.compile("|".join(map(whole, sorted(terms))))


def word_count(text: str) -> int:
    return len(text.split())


def _parse(html: str, build):
    html = _XML_DECL.sub("", html, count=1).lstrip("\ufeff")
    if not html.isascii():
        html = html.encode("utf-8", "replace").decode("utf-8")
    return build(html, parser=lxml_html.HTMLParser(huge_tree=True))


def parse_html(html: str):
    """Parse HTML of any depth or size, tolerating a leading XML declaration."""
    return _parse(html, lxml_html.fromstring)


def parse_document(html: str):
    """Like parse_html, but always returns the ``<html>`` root, even for a fragment."""
    return _parse(html, lxml_html.document_fromstring)


def _broken_text(el: Tag, separator: str) -> str:
    """Text of an element with *separator* wherever a block or line break separates words."""
    parts: list[str] = []
    for node in el.descendants:
        previous = node.previous_sibling
        if (isinstance(previous, Tag) and previous.name not in _INLINE) or (isinstance(node, Tag) and node.name not in _INLINE):
            parts.append(separator)
        if type(node) in (NavigableString, CData):
            parts.append(node)
    return "".join(parts)


def element_text(el: Tag) -> str:
    """Text of an element on one line."""
    if el.name in ("script", "style", "template"):
        return el.get_text(strip=True)
    return " ".join(_broken_text(el, " ").split())


def element_lines(el: Tag) -> str:
    """Text of an element with each block, and each line of the source, on its own line."""
    lines = (" ".join(line.split()) for line in _broken_text(el, "\n").splitlines())
    return "\n".join(line for line in lines if line)


def inline_text(el) -> str:
    """element_text for an lxml element."""
    parts: list[str] = []
    for event, node in etree.iterwalk(el, events=("start", "end", "comment", "pi")):
        is_element = isinstance(node.tag, str)
        if is_element and node.tag not in _INLINE:
            parts.append(" ")
        if event == "start" and node.tag not in ("script", "style", "template"):
            parts.append(node.text or "")
        if event != "start" and node is not el:
            parts.append(node.tail or "")
    return " ".join("".join(parts).split())


_INVISIBLE = ("script", "style", "noscript", "template", "svg")


def visible_text(html: str) -> str:
    """Text a reader would see, without script, style or template payloads."""
    if not html or not html.strip():
        return ""
    try:
        tree = parse_html(html)
    except Exception:
        return ""
    for el in list(tree.iter(*_INVISIBLE)):
        if el.getparent() is not None:
            el.drop_tree()
    return tree.text_content().strip()


class _TreeBuilder(LXMLTreeBuilder):
    def default_parser(self, encoding):
        return partial(etree.HTMLParser, huge_tree=True)


def make_soup(html: str) -> BeautifulSoup:
    """Parse HTML with lxml, falling back to html.parser."""
    try:
        return BeautifulSoup(html, builder=_TreeBuilder)
    except Exception:
        return BeautifulSoup(html, "html.parser")
