from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator

import orjson
from lxml import etree

from pawgrab.engine.markdown import BLOCK_TAGS, HEADING_TAGS, MarkdownRenderer, code_text, expand_spans, is_layout_table, own_rows, spanning_cell
from pawgrab.engine.mathml import has_math, normalize_math
from pawgrab.engine.ranking import bm25_scores
from pawgrab.engine.table_extractor import csv_safe
from pawgrab.models.common import OutputFormat
from pawgrab.utils.text import parse_html

_TEXT_BREAK_TAGS = BLOCK_TAGS | HEADING_TAGS | {"br", "td", "th"}
_TEXT_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "head"})
_XML_ILLEGAL = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

_EMPTY_OUTPUT = {
    OutputFormat.MARKDOWN: "",
    OutputFormat.TEXT: "",
    OutputFormat.HTML: "",
    OutputFormat.JSON: "[]",
    OutputFormat.CSV: "",
    OutputFormat.XML: "<document/>",
}


def convert(html: str, fmt: OutputFormat, *, base_url: str = "") -> str:
    """Convert cleaned HTML to the requested format.
    @param base_url str - page address, makes Markdown links and images absolute
    """
    if not html or not html.strip():
        return _EMPTY_OUTPUT.get(fmt, "")
    match fmt:
        case OutputFormat.MARKDOWN:
            return _filter_link_noise(html_to_markdown(html, base_url))
        case OutputFormat.TEXT:
            return html_to_text(html)
        case OutputFormat.HTML:
            return html
        case OutputFormat.JSON:
            return html_to_json(html)
        case OutputFormat.CSV:
            return html_to_csv(html)
        case OutputFormat.XML:
            return html_to_xml(html)


def _parse(html_str: str):
    """Parse HTML to an lxml tree with formulas as TeX, or None when it holds no element."""
    if not html_str or not html_str.strip():
        return None
    try:
        tree = parse_html(html_str)
    except etree.ParserError:
        return None
    if has_math(html_str):
        normalize_math(tree)
    return tree


def html_to_markdown(html_str: str, base_url: str = "") -> str:
    """Convert HTML to CommonMark with GFM extensions.
    @param base_url str - page address, makes links and images absolute
    """
    tree = _parse(html_str)
    return MarkdownRenderer(tree, base_url).render() if tree is not None else ""


def html_to_text(html: str) -> str:
    tree = _parse(html)
    return _text_from_tree(tree) if tree is not None else ""


def _text_from_tree(tree) -> str:
    """Render text with structural breaks, joining wrapped source lines and keeping code as written."""
    lines: list[str] = []
    current: list[str] = []

    def end_line() -> None:
        text = " ".join("".join(current).split())
        if text:
            lines.append(text)
        current.clear()

    def add(text: str | None) -> None:
        if not text:
            return
        if not current and lines and lines[-1] and "\n" in text[: len(text) - len(text.lstrip())]:
            lines.append("")
        if current or not text.isspace():
            current.append(text)

    walk = etree.iterwalk(tree, events=("start", "end", "comment", "pi"))
    for event, el in walk:
        if event == "start":
            if el.tag in _TEXT_SKIP_TAGS:
                walk.skip_subtree()
                continue
            if el.tag in _TEXT_BREAK_TAGS:
                end_line()
            if el.tag == "pre":
                lines += code_text(el).split("\n")
                walk.skip_subtree()
                continue
            add(el.text)
        else:
            if event == "end" and el.tag in _TEXT_BREAK_TAGS:
                end_line()
            if el is not tree:
                add(el.tail)
    end_line()
    return "\n".join(lines).strip("\n")


def _content_blocks(tree) -> Iterator[tuple[str, str]]:
    """Yield ``(tag, text)`` for every heading, list item, table row, code block and paragraph, each text once."""
    owners: list = []
    current: list[str] = []

    def take() -> list[tuple[str, str]]:
        text = " ".join("".join(current).split())
        current.clear()
        return [(owners[-1].tag if owners else "p", text)] if text else []

    walk = etree.iterwalk(tree, events=("start", "end", "comment", "pi"))
    for event, el in walk:
        tag = el.tag if isinstance(el.tag, str) else ""
        owning = tag in HEADING_TAGS or tag in ("li", "dt", "dd", "tr")
        if event == "start":
            if tag in _TEXT_SKIP_TAGS:
                walk.skip_subtree()
                continue
            if owning or tag == "pre" or (tag in BLOCK_TAGS and not owners):
                yield from take()
            elif tag in _TEXT_BREAK_TAGS:
                current.append(" ")
            if tag in ("td", "th") and "".join(current).strip():
                current.append("| ")
            if owning:
                owners.append(el)
            elif tag == "pre":
                if text := code_text(el):
                    yield "pre", text
                walk.skip_subtree()
                continue
            current.append(el.text or "")
        else:
            if event == "end" and owning:
                yield from take()
                owners.pop()
            elif tag in _TEXT_BREAK_TAGS:
                if tag in BLOCK_TAGS and not owners:
                    yield from take()
                else:
                    current.append(" ")
            if el is not tree:
                current.append(el.tail or "")
    yield from take()


def html_to_json(html: str) -> str:
    """Convert HTML to a JSON list of headings, each with the text blocks beneath it."""
    tree = _parse(html)
    if tree is None:
        return "[]"
    sections: list[dict] = []
    for tag, text in _content_blocks(tree):
        if tag in HEADING_TAGS:
            sections.append({"heading": text, "level": int(tag[1]), "content": []})
        elif sections:
            sections[-1]["content"].append(text)
        else:
            sections.append({"heading": "", "level": 0, "content": [text]})
    return orjson.dumps(sections).decode()


def html_to_csv(html: str) -> str:
    """Convert HTML tables to CSV, or tag/text pairs when there are none."""
    tree = _parse(html)
    if tree is None:
        return ""
    buf = io.StringIO()
    writer = csv.writer(buf)
    tables = [table for table in tree.iter("table") if not (is_layout_table(table) and next(table.iterdescendants("table"), None) is not None)]
    for table in tables:
        rows = [[spanning_cell(cell, " ".join(_text_from_tree(cell).split())) for cell in row.iterchildren("td", "th")] for row in own_rows(table)]
        writer.writerows([csv_safe(value) for value in row] for row in expand_spans(rows, repeat=True))
        writer.writerow([])
    if not tables:
        writer.writerow(["section", "content"])
        writer.writerows([tag, csv_safe(text)] for tag, text in _content_blocks(tree))
    return buf.getvalue().strip("\r\n")


def html_to_xml(html: str) -> str:
    tree = _parse(html)
    if tree is None:
        return "<document/>"
    root = ElementTree.Element("document")
    for tag, text in _content_blocks(tree):
        ElementTree.SubElement(root, tag).text = _XML_ILLEGAL.sub("", text)
    return f"<?xml version='1.0' encoding='UTF-8'?>\n{ElementTree.tostring(root, encoding='unicode')}"


_FENCE = re.compile(r"(?:[ >]|[-*] |\d+[.)] )*(`{3,})[^`]*$")
_SKIP_NAV = re.compile(r"(?:skip\s+(?:to\s+)?(?:main\s+)?content|main\s+content\s*\+?\s*sidebar|jump\s+to\s+(?:main\s+)?content)", re.I)
_LABEL = r"(?>\\.|`[^`\n]*`|!\[(?>\\.|[^\[\]\\\n])*\]\((?>[^\s()]|\([^\s()]*\))*\)|\[(?>\\.|[^\[\]\\\n])*\]|[^\[\]\\\n])*+"
_LINK = rf"\[(?P<text>{_LABEL})\]\((?P<url>(?>[^\s()\\]|\\.|\([^\s()]*\))+)\)"
_LINK_OR_CODE = re.compile(rf"\\.|(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)|{_LINK}")
_NAV_LINKS = re.compile(rf"(?:\!?{_LINK.replace('?P<text>', '?:').replace('?P<url>', '?:')}\s*[|·•\-]?\s*){{3,}}+")


def _marked_lines(markdown: str) -> Iterator[tuple[str, bool]]:
    """Yield each line with whether it belongs to a fenced code block."""
    fence = ""
    for line in markdown.split("\n"):
        if fence:
            closing = line.strip(" >")
            yield line, True
            if len(closing) >= len(fence) and not closing.strip("`"):
                fence = ""
        else:
            opening = _FENCE.match(line)
            fence = opening[1] if opening else ""
            yield line, bool(opening)


def _filter_link_noise(markdown: str) -> str:
    """Drop skip-navigation text and lines that are only a run of links, outside code blocks."""
    kept: list[str] = []
    for line, is_code in _marked_lines(markdown):
        stripped = line.strip()
        if not is_code:
            if _SKIP_NAV.fullmatch(stripped) or (stripped.count("](") >= 3 and _NAV_LINKS.fullmatch(stripped)):
                continue
            if not stripped and kept and not kept[-1].strip():
                continue
        kept.append(line)
    return "\n".join(kept).strip("\n")


def markdown_with_citations(markdown: str) -> str:
    """Replace inline Markdown links with numbered references listed at the end."""
    numbers: dict[str, int] = {}

    def replace(match: re.Match) -> str:
        if match["url"] is None:
            return match[0]
        return f"[{match['text']}][{numbers.setdefault(match['url'], len(numbers) + 1)}]"

    body = "\n".join(line if is_code else _LINK_OR_CODE.sub(replace, line) for line, is_code in _marked_lines(markdown))
    if not numbers:
        return body
    return body + "\n\n---\n\n**References**\n\n" + "\n".join(f"[{number}]: {url}" for url, number in numbers.items())


def fit_markdown(markdown: str, query: str, *, top_k: int = 5, min_score: float = 0.0) -> str:
    """Keep the sections most relevant to a query (BM25), in document order."""
    if not query or not markdown.strip():
        return markdown
    sections = _split_by_headings(markdown)
    if len(sections) <= 1:
        return markdown
    scores = bm25_scores(query, sections)
    ranked = sorted((i for i, score in enumerate(scores) if score > min_score), key=lambda i: scores[i], reverse=True)
    if not ranked:
        return markdown
    return "\n\n".join(sections[i] for i in sorted(ranked[:top_k]))


def _split_by_headings(markdown: str) -> list[str]:
    sections: list[list[str]] = [[]]
    for line, is_code in _marked_lines(markdown):
        if not is_code and re.match(r"#{1,6}\s", line) and sections[-1]:
            sections.append([])
        sections[-1].append(line)
    return [text for section in sections if (text := "\n".join(section).strip("\n"))]
