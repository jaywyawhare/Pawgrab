from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass

from lxml import etree

from pawgrab.engine.markdown import HEADING_TAGS
from pawgrab.utils.text import parse_html

_BLOCK = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "dt", "dd", "pre", "blockquote", "td", "th", "caption", "figcaption",
    "div", "section", "article", "main", "aside", "header", "footer", "nav", "ul", "ol", "dl", "table", "tr", "form",
    "fieldset", "details", "summary", "address", "figure", "body",
}  # fmt: skip
_DROP = {"script", "style", "noscript", "template", "svg", "head", "iframe", "button", "select", "option", "textarea"}
_KEPT_TAGS = HEADING_TAGS | {"pre", "blockquote"}

MAX_BLOCKS = 1500
MAX_LISTING_CHARS = 60_000

INSTRUCTIONS = """You are given the text blocks of a web page, one per line as `id|tag|text` (long text is cut short with …).
Select the blocks that make up the page's MAIN CONTENT: the title/headline and everything a reader came for:
article or post body, its headings, lists, tables and code; product name, price, description and specifications;
every post in a forum thread or Q&A; the entries of a listing, search-result or category page; documentation text.
Exclude site chrome: navigation menus, breadcrumbs, headers, footers, sidebars, cookie/consent notices, newsletter
and social-share prompts, ads, login prompts, "related/recommended/popular" link lists, and legal boilerplate.
Answer with JSON only: {"keep": ["3-17", "20", "24-31"]}, ids or inclusive ranges, in page order."""

KEEP_SCHEMA = {
    "type": "object",
    "properties": {"keep": {"type": "array", "items": {"type": "string"}}},
    "required": ["keep"],
    "additionalProperties": False,
}


@dataclass
class Block:
    tag: str
    text: str


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def segment(html: str) -> list[Block]:
    """Blocks in document order, each owning its text outside nested blocks."""
    tree = parse_html(html)
    for el in list(tree.iter()):
        if _local(el.tag) in _DROP and el.getparent() is not None:
            el.drop_tree()
    body = tree.find(".//body")
    root = body if body is not None else tree
    blocks: list[Block] = []

    def own_text(el) -> str:
        parts = [el.text or ""]
        for child in el:
            if isinstance(child.tag, str) and _local(child.tag) not in _BLOCK:
                parts.append("\n" if _local(child.tag) == "br" else own_text(child))
            parts.append(child.tail or "")
        return "".join(parts)

    def walk(el) -> None:
        tag = _local(el.tag)
        if tag in _BLOCK:
            text = own_text(el).strip() if tag == "pre" else re.sub(r"\s+", " ", own_text(el)).strip()
            if text:
                blocks.append(Block(tag, text))
        for child in el:
            if isinstance(child.tag, str):
                walk(child)

    walk(root)
    return blocks


def _preview(text: str, cap: int) -> str:
    flat = " ".join(text[: cap * 4].split())
    return flat if len(flat) <= cap and len(text) <= cap * 4 else flat[:cap] + "…"


def listing(blocks: list[Block]) -> str:
    """One ``id|tag|text`` line per block, shortened to fit the budget."""
    for cap in (200, 120, 70, 40):
        lines = [f"{i}|{b.tag}|{_preview(b.text, cap)}" for i, b in enumerate(blocks)]
        out = "\n".join(lines)
        if len(out) <= MAX_LISTING_CHARS:
            return out
    return out[:MAX_LISTING_CHARS]


def parse_keep(raw: list | str, n: int) -> list[int]:
    items = raw if isinstance(raw, list) else re.split(r"[,\s]+", str(raw))
    keep: set[int] = set()
    for item in items:
        m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", str(item))
        if not m:
            continue
        a = min(int(m.group(1)[:9]), n)
        b = min(int((m.group(2) or m.group(1))[:9]), n)
        keep.update(i for i in range(min(a, b), max(a, b) + 1) if i < n)
    return sorted(keep)


def render(blocks: list[Block], keep: list[int]) -> str:
    out: list[str] = []
    in_list = False
    for i in keep:
        b = blocks[i]
        text = html_lib.escape(b.text)
        if b.tag == "li":
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{text}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        tag = b.tag if b.tag in _KEPT_TAGS else "p"
        out.append(f"<{tag}>{text}</{tag}>")
    if in_list:
        out.append("</ul>")
    return "<div>" + "".join(out) + "</div>"


async def llm_content_html(html: str, provider) -> str | None:
    """Main-content HTML chosen by an LLMProvider, or None to fall back to rules."""
    try:
        blocks = segment(html)
    except (etree.ParserError, ValueError):
        return None
    if not blocks or len(blocks) > MAX_BLOCKS:
        return None
    result = await provider.extract(listing(blocks), INSTRUCTIONS, json_schema=KEEP_SCHEMA)
    keep = parse_keep((result or {}).get("keep") or [], len(blocks))
    if not keep:
        return None
    return render(blocks, keep)
