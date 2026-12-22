from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from itertools import groupby
from typing import NamedTuple
from urllib.parse import unquote

from lxml import etree

from pawgrab.engine.links import absolute_url, image_source, is_tracking_pixel, page_base

SKIP_TAGS = frozenset("script style noscript svg template head iframe object canvas video audio map select datalist option textarea rp".split())
HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
BLOCK_TAGS = frozenset(
    "p div section article main header footer nav aside address form fieldset legend figure figcaption details summary hgroup center dialog search "
    "blockquote ul ol menu dir li dl dt dd table caption thead tbody tfoot tr pre hr".split()
)
_LIST_TAGS = frozenset({"ul", "ol", "menu", "dir"})
_CODE_TAGS = frozenset({"code", "kbd", "samp", "tt"})
_BUTTON_TAGS = frozenset({"button", "clipboard-copy"})
_LINK_BLOCKS = tuple((BLOCK_TAGS | HEADING_TAGS) - {"tr", "tbody", "thead", "tfoot", "caption"})

_STRONG, _EM, _STRIKE = 1, 2, 4
_STYLE_OF = {"strong": _STRONG, "b": _STRONG, "dt": _STRONG, "summary": _STRONG, "em": _EM, "i": _EM, "del": _STRIKE, "s": _STRIKE, "strike": _STRIKE}
_ON = {_STRONG: "\x01", _EM: "\x03", _STRIKE: "\x05"}
_OFF = {_STRONG: "\x02", _EM: "\x04", _STRIKE: "\x06"}
_SWITCH = {char: (style, step) for table, step in ((_ON, 1), (_OFF, -1)) for style, char in table.items()}
_DELIMITER = {_STRONG: "**", _EM: "*", _STRIKE: "~~"}
_SWITCHES = re.compile("([\x01-\x06])")
_BREAK = "\n"
_MAX_NESTING = 100

_WHITESPACE = re.compile(r"[\s\x00-\x1f\x7f]+")
_INVISIBLE = re.compile("[\u200b\u2060\ufeff\u00ad]")
_SPECIAL = re.compile(r"\\(?=[!-/:-@\[-`{-~]|$)|[`*_]|\](?=[(\[:])|<(?=[A-Za-z/!?])|&(?=#?\w+;)|~(?=~)|(?<=~)~")
_LINE_START = re.compile(r"(?:#{1,6}|[-+*])(?=\s|$)|>|=+\s*$|-{2,}\s*$")
_LINE_NUMBER = re.compile(r"(\d{1,9})([.)])(?=\s|$)")
_TEX_TEXT = re.compile(r"\\\((?P<inline>.{1,2000}?)\\\)|\\\[(?P<display>.{1,2000}?)\\\]|(?P<dollars>\$\$(?=[^$]*[\\^_=])[^$]+\$\$)", re.S)
_TEX_SOURCE = re.compile(r"\s*(?:\$\$(?P<d1>.+)\$\$|\\\[(?P<d2>.+)\\\]|\$(?P<i1>.+)\$|\\\((?P<i2>.+)\\\))\s*", re.S)
_TRAILING = ".,:;!?\"'”’»。，：；！？、…"
_LEADING = "\"'“‘«¿¡"

_COPY_CONTROL = re.compile(r"\bcopy\b|clipboard", re.I)
_GUTTER = re.compile(
    r"(?:^|\s)(?:line-?numbers?-rows|linenos?|linenodiv|lineno|line-?numbers?|lnt?|gutter|rouge-gutter|gl|blob-num|hljs-ln-(?:numbers|n)|"
    r"react-syntax-highlighter-line-number|(?:code|css)-?line-?numbers?)(?:\s|$)",
    re.I,
)
_CODE_LINE = re.compile(r"(?:^|\s)(?:line|token-line|code-line|view-line|cl)(?:\s|$)|highlight-(?:code-)?line")
_PERMALINK = re.compile(r"(?:^|\s)(?:headerlink|header-?anchor|hash-link|anchor-?link|heading-?(?:anchor|link)|permalink|anchor)(?:\s|$)", re.I)
_PERMALINK_SYMBOLS = frozenset({"", "#", "¶", "§", "🔗", "¤"})
_PERMALINK_WORDS = frozenset({"link", "permalink", "copy link", "direct link"})
_EDIT_LINK = re.compile(r"(?:^|\s)(?:mw-editsection|mw-cite-backlink)(?:\s|$)")
_LANGUAGE = re.compile(r"(?:^|\s)(?:(?:language|lang|highlight-source)[-:]|brush:\s*)([\w+#.-]+)", re.I)
_WRAPPER_LANGUAGE = re.compile(r"(?:^|\s)(?:language|highlight-source|highlight)-([\w+#.-]+)", re.I)
_BARE_LANGUAGE = re.compile(r"(?:^|\s)(?:hljs|sourceCode|prettyprint)\s+(?!hljs|language-|lang-|lineno|linenums)([\w+#.-]+)")
_NOT_A_LANGUAGE = frozenset("none undefined null text txt plain plaintext default auto nohighlight no-highlight notranslate source copy wrap".split())
_CODE_TABLE = re.compile(r"(?:^|\s)(?:highlighttable|rouge-table|lntable|hljs-ln|js-file-line-container|crayon-table|syntaxhighlighter)(?:\s|$)")
_ORDINAL = re.compile(r"(?:st|nd|rd|th|e|er|re|o|a|tm|sm|\W+)$", re.I)
_NOTE_LABEL = re.compile(r"[^\s\[\]^\\]{1,20}")


class _Block(NamedTuple):
    kind: str
    text: str
    marker: str = ""


class _Frame:
    __slots__ = ("el", "kind", "inline", "blocks", "buf", "styles", "rows", "broke", "data")

    def __init__(self, el, kind: str, *, inline: bool = False, styles: int = 0, data: str = ""):
        self.el = el
        self.kind = kind
        self.inline = inline
        self.styles = styles
        self.data = data
        self.blocks: list[_Block] = []
        self.buf: list[str] = []
        self.rows: list[list[Cell]] = []
        self.broke = False


class Cell(NamedTuple):
    text: str
    colspan: int = 1
    rowspan: int = 1


def _classes(el) -> str:
    return el.get("class") or ""


@lru_cache(maxsize=4096)
def _matches(pattern: re.Pattern, classes: str) -> bool:
    return pattern.search(classes) is not None


def _is_punctuation(char: str) -> bool:
    return unicodedata.category(char)[0] in "PS"


def _fence(text: str, minimum: int) -> str:
    return "`" * max(minimum, max((len(run) for run in re.findall("`+", text)), default=0) + 1)


def code_span(text: str) -> str:
    """Render inline code, widening the delimiter past any backticks in the text."""
    text = " ".join(text.replace("\u200b", "").split())
    if not text:
        return ""
    fence = _fence(text, 1) if "`" in text else "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _escape(text: str) -> str:
    def replace(match: re.Match) -> str:
        char, at = match[0], match.start()
        before, after = text[at - 1 : at], text[at + 1 : at + 2]
        if char in "*_" and before == " " and after == " ":
            return char
        if char == "_" and before.isalnum() and after.isalnum():
            return char
        return "\\" + char

    return _SPECIAL.sub(replace, text)


def _escape_line(line: str) -> str:
    if _LINE_START.match(line):
        return "\\" + line
    return _LINE_NUMBER.sub(r"\1\\\2", line, count=1) if _LINE_NUMBER.match(line) else line


def _indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + line if line else line for line in text.split("\n"))


def _runs(text: str, styles: int) -> list[list]:
    """Split inline text into ``[text, styles]`` runs, leaving whitespace unstyled at style boundaries."""
    depth = {style: int(bool(styles & style)) for style in _DELIMITER}
    pieces: list[list] = []
    for part in _SWITCHES.split(text):
        if part in _SWITCH:
            style, step = _SWITCH[part]
            depth[style] = max(0, depth[style] + step)
        elif part:
            active = sum(style for style, count in depth.items() if count)
            for space, group in groupby(re.split(r"(^\s+|\s+$)", part), key=lambda piece: not piece.strip()):
                joined = "".join(group)
                if joined:
                    pieces.append([joined, None if space else active])
    runs: list[list] = []
    for i, (piece, active) in enumerate(pieces):
        if active is None:
            before = runs[-1][1] if runs else 0
            active = before & next((later for _, later in pieces[i + 1 : i + 3] if later is not None), 0)
        if runs and runs[-1][1] == active:
            runs[-1][0] += piece
        else:
            runs.append([piece, active])
    return runs


def _settle(runs: list[list], style: int) -> None:
    """Drop or shrink regions of *style* whose delimiters CommonMark would not recognise."""
    start = 0
    while start < len(runs):
        if not runs[start][1] & style:
            start += 1
            continue
        end = start
        while end + 1 < len(runs) and runs[end + 1][1] & style:
            end += 1
        before = runs[start - 1][0][-1] if start else " "
        after = runs[end + 1][0][0] if end + 1 < len(runs) else " "
        crossing = start and runs[start - 1][1] & ~runs[start][1] and not before.isspace()
        while runs[end][0][-1] in _TRAILING and len(runs[end][0]) > 1 and not (after.isspace() or _is_punctuation(after)):
            after = runs[end][0][-1]
            runs[end][0] = runs[end][0][:-1]
            if end + 1 < len(runs):
                runs[end + 1][0] = after + runs[end + 1][0]
        while runs[start][0][0] in _LEADING and len(runs[start][0]) > 1 and not (before.isspace() or _is_punctuation(before)):
            before = runs[start][0][0]
            runs[start][0] = runs[start][0][1:]
            runs[start - 1][0] += before
        first, last = runs[start][0][0], runs[end][0][-1]
        opens = not _is_punctuation(first) or before.isspace() or _is_punctuation(before)
        closes = not _is_punctuation(last) or after.isspace() or _is_punctuation(after)
        if crossing or not opens or not closes or first.isspace() or last.isspace():
            for i in range(start, end + 1):
                runs[i][1] &= ~style
        start = end + 1


def resolve_styles(text: str, styles: int = 0) -> str:
    """Turn style switches into Markdown delimiters."""
    if not styles and not _SWITCHES.search(text):
        return text
    runs = _runs(text, styles)
    for style in _DELIMITER:
        _settle(runs, style)
    out: list[str] = []
    stack: list[int] = []
    for i, (piece, active) in enumerate(runs):
        while stack and any(not active & style for style in stack):
            out.append(_DELIMITER[stack.pop()])
        opening = [style for style in _DELIMITER if active & style and style not in stack]
        if len(opening) > 1:
            opening.sort(key=lambda style: next((j for j in range(i, len(runs)) if not runs[j][1] & style), len(runs)), reverse=True)
        for style in opening:
            out.append(_DELIMITER[style])
            stack.append(style)
        out.append(piece)
    out.extend(_DELIMITER[style] for style in reversed(stack))
    return "".join(out)


def _lines(text: str) -> list[str]:
    return [line for line in (" ".join(line.split()) for line in text.split(_BREAK)) if line]


def _join(blocks: list[_Block], *, tight: bool = False) -> str:
    out: list[str] = []
    for i, block in enumerate(blocks):
        if i:
            previous = blocks[i - 1]
            touching = block.kind == previous.kind and block.kind in ("item", "note")
            nested = tight and previous.kind == "text" and block.kind == "list" and block.marker in "-*"
            out.append("\n" if touching or nested else "\n\n")
        out.append(f"- {block.text}" if block.kind == "item" else block.text)
    return "".join(out)


def _span(cell, name: str, limit: int) -> int:
    try:
        value = int((cell.get(name) or "1").strip())
    except ValueError:
        return 1
    return min(value, limit) if value > 0 else (limit if name == "rowspan" and value == 0 else 1)


def spanning_cell(el, text: str) -> Cell:
    """Pair a cell's *text* with its spans, capped at the HTML limits."""
    return Cell(text, _span(el, "colspan", 1000), _span(el, "rowspan", 65534))


def expand_spans(rows: list[list[Cell]], *, repeat: bool = False) -> list[list[str]]:
    """Lay cells out on a rectangular grid; *repeat* copies a spanning cell into every slot it covers."""
    grid: list[list[str]] = []
    pending: dict[int, tuple[int, str]] = {}
    width = 0
    for r, row in enumerate(rows):
        line: dict[int, str] = {}
        carried: dict[int, tuple[int, str]] = {}
        for column, (left, text) in pending.items():
            line[column] = text
            if left > 1:
                carried[column] = (left - 1, text)
        column = 0
        for cell in row:
            while column in line:
                column += 1
            width = max(width, column + 1)
            for offset in range(cell.colspan):
                text = cell.text if repeat or not offset else ""
                line.setdefault(column + offset, text)
                if cell.rowspan > 1 and r + 1 < len(rows):
                    carried[column + offset] = (cell.rowspan - 1, cell.text if repeat else "")
            column += cell.colspan
        pending = carried
        grid.append([line.get(c, "") for c in range(max(line, default=-1) + 1)])
    return [(line + [""] * (width - len(line)))[:width] for line in grid]


def gfm_table(rows: list[list[Cell]]) -> str:
    """Render rows as a GFM table whose first row is the header."""
    grid = [row for row in expand_spans(rows) if any(row)]
    if not grid:
        return ""
    lines = ["| " + " | ".join(row) + " |" for row in grid]
    lines.insert(1, "| " + " | ".join(["---"] * len(grid[0])) + " |")
    return "\n".join(lines)


def own_rows(table) -> list:
    return table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")


def is_layout_table(table) -> bool:
    """True for a table that positions content rather than tabulating data."""
    if (table.get("role") or "").lower() in ("presentation", "none"):
        return True
    rows = [row.xpath("./td | ./th") for row in own_rows(table)]
    has_header = any(cell.tag == "th" for row in rows for cell in row)
    if not has_header and next(table.iterdescendants("table"), None) is not None:
        return True
    if max(map(len, rows), default=0) <= 1:
        return not has_header or len(rows) <= 1
    if has_header:
        return False
    return next(table.iterdescendants("pre", *HEADING_TAGS), None) is not None or any(len(cell.text_content()) > 1000 for row in rows for cell in row)


def code_text(el) -> str:
    """Text of a code block: line breaks kept, line-number gutters and copy buttons dropped."""
    out: list[str] = []
    marks: list[tuple] = []

    def fresh() -> bool:
        return not out or out[-1].endswith("\n")

    walk = etree.iterwalk(el, events=("start", "end", "comment", "pi"))
    for event, node in walk:
        tag = node.tag if isinstance(node.tag, str) else ""
        if event == "start":
            classes = _classes(node)
            if node is not el:
                is_gutter = _matches(_GUTTER, classes) and not re.search(r"[^\W\d_]", "".join(node.itertext()))
                if tag in SKIP_TAGS or tag in _BUTTON_TAGS or is_gutter:
                    walk.skip_subtree()
                    continue
            if tag == "br":
                out.append("\n")
            elif node is not el and (tag in BLOCK_TAGS or _matches(_CODE_LINE, classes) or node.get("data-line") is not None):
                if tag in BLOCK_TAGS and tag not in ("table", "tbody") and not fresh():
                    out.append("\n")
                marks.append((node, len(out)))
            if node.text:
                out.append(node.text)
        else:
            if marks and marks[-1][0] is node:
                _, at = marks.pop()
                following = node.getnext()
                ends_line = tag in BLOCK_TAGS or (following is not None and not (node.tail or "").strip("\r") and following.tag == node.tag)
                if "highlight-" in _classes(node):
                    ends_line = ends_line or following is None or following.tag != "br"
                if ends_line and not (node.tail or "").startswith("\n") and not (len(out) > at and out[-1].endswith("\n")):
                    out.append("\n")
            if node is not el and node.tail:
                out.append(node.tail)
    text = "".join(out).replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    return re.sub(r"\A(?:[ \t]*\n)+", "", _INVISIBLE.sub("", text)).rstrip()


def code_language(el) -> str:
    """Language named by the block, its <code>, or a close wrapper."""
    nodes = [el, *el.iterdescendants("code", "pre")][:3]
    candidates = [value for node in nodes for value in (node.get("data-language"), node.get("data-lang"), node.get("lang") if node.tag == "code" else None)]
    candidates += [match[1] for node in nodes for match in _LANGUAGE.finditer(_classes(node))]
    candidates += [match[1] for node in nodes if (match := _BARE_LANGUAGE.search(_classes(node)))]
    for depth, parent in enumerate(el.iterancestors()):
        if depth > 5 or parent.tag not in ("div", "figure", "td", "tr", "tbody", "table", "pre", "code"):
            break
        candidates.append(parent.get("data-lang") or parent.get("data-language"))
        candidates += [match[1] for match in _WRAPPER_LANGUAGE.finditer(_classes(parent))]
    for candidate in candidates:
        name = (candidate or "").strip().lower()
        if name and name not in _NOT_A_LANGUAGE and re.fullmatch(r"[\w+#.-]{1,20}", name):
            return name
    return ""


def _code_tables(table):
    """The code cell of a line-numbered listing laid out as a table, or None for any other table."""
    pres = [pre for pre in table.iterdescendants("pre") if not any(_matches(_GUTTER, _classes(node)) for node in (pre, *pre.iterancestors("td", "div")))]
    if _matches(_CODE_TABLE, _classes(table)):
        return pres[0] if len(pres) == 1 else table
    if len(pres) != 1 or len(table.xpath("./tr | ./tbody/tr")) != 1:
        return None
    others = [cell for cell in table.xpath("./tr/td | ./tbody/tr/td") if cell is not next(pres[0].iterancestors("td"), None)]
    return pres[0] if others and all(re.fullmatch(r"[\d\s]+", cell.text_content()) for cell in others) else None


class MarkdownRenderer:
    def __init__(self, tree, base_url: str = ""):
        self.tree = tree
        self.page_url = base_url
        self.base_url = page_base(tree, base_url)
        self.frames = [_Frame(tree, "root")]
        self.top = self.frames[0]
        self.active = {_STRONG: 0, _EM: 0, _STRIKE: 0}
        self.card: tuple | None = None
        self.links = 0
        self.closing_tags: dict = {}
        self.note_refs, self.note_defs, self.backrefs = self._find_notes()

    def render(self) -> str:
        walk = etree.iterwalk(self.tree, events=("start", "end", "comment", "pi"))
        for event, el in walk:
            if event == "start":
                if self._start(el, el.tag):
                    self._text(el.text)
                else:
                    walk.skip_subtree()
                    continue
            else:
                if event == "end":
                    self._end(el, el.tag)
                if el is not self.tree:
                    self._text(el.tail)
        self._flush()
        return _join(self.top.blocks)

    def _start(self, el, tag: str) -> bool:
        """Open *el*; False when its subtree needs no further walking."""
        if tag in SKIP_TAGS or _matches(_EDIT_LINK, _classes(el)):
            return False
        if tag == "br":
            self._line_break()
        elif tag == "pre":
            self._code_block(el)
            return False
        elif tag in _CODE_TAGS:
            return self._inline_code(el)
        elif tag == "a":
            return self._open_link(el)
        elif tag == "img":
            self._image(el)
        elif tag == "input":
            if (el.get("type") or "").lower() == "checkbox" and self.top.kind == "item" and not self.top.blocks and not "".join(self.top.buf).strip():
                self.top.buf.append("[x] " if "checked" in el.attrib else "[ ] ")
        elif tag in _BUTTON_TAGS:
            label = f"{_classes(el)} {el.get('aria-label') or ''} {el.get('title') or ''} {el.text_content()[:40]}"
            if _COPY_CONTROL.search(label):
                return False
            self._space()
        elif tag == "span" and self._special_span(el):
            return False
        elif tag in ("sup", "sub"):
            self._script_tag(el, tag)
        elif tag in BLOCK_TAGS or tag in HEADING_TAGS:
            if not self._open_block(el, tag):
                return False
        elif tag in ("td", "th"):
            if self.top.kind == "table":
                if not self.top.rows:
                    self.top.rows.append([])
                self._push(el, "cell", inline=True)
            else:
                self._space()
        elif tag == "q":
            self.top.buf.append('"')
        if tag in _STYLE_OF:
            self._style(_STYLE_OF[tag], 1)
        return True

    def _end(self, el, tag: str) -> None:
        if tag in _STYLE_OF and tag not in SKIP_TAGS:
            self._style(_STYLE_OF[tag], -1)
        if self.top.el is el and len(self.frames) > 1:
            self._pop()
        elif tag in BLOCK_TAGS:
            self._boundary()
        elif tag == "button" or tag in ("td", "th"):
            self._space()
        elif tag in ("sup", "sub"):
            self.top.buf.append(self.closing_tags.pop(el, ""))
        elif tag == "q":
            self.top.buf.append('"')
        if self.card and self.card[0] is el:
            self.card = None

    def _open_block(self, el, tag: str) -> bool:
        self._boundary()
        if self.top.inline:
            return tag != "hr"
        nested = len(self.frames) < _MAX_NESTING
        if el in self.note_defs and nested:
            self._push(el, "note", data=self.note_defs[el])
        elif tag in HEADING_TAGS:
            self._push(el, "heading", inline=True)
        elif tag == "hr":
            self.top.blocks.append(_Block("rule", "***" if self.top.kind == "item" else "---"))
            return False
        elif tag == "table":
            listing = _code_tables(el)
            if listing is not None:
                self._code_block(listing)
                return False
            if not is_layout_table(el):
                self._push(el, "table")
        elif tag == "tr" and self.top.kind == "table":
            self.top.rows.append([])
        elif nested and tag == "blockquote":
            self._push(el, "quote")
        elif nested and tag in _LIST_TAGS:
            self._push(el, "list")
        elif nested and tag == "li":
            self._push(el, "item")
        return True

    def _push(self, el, kind: str, *, inline: bool = False, data: str = "") -> None:
        styles = 0 if kind == "link" else self._active_styles()
        self.top = _Frame(el, kind, inline=inline, styles=styles, data=data)
        self.frames.append(self.top)

    def _pop(self) -> None:
        frame = self.top
        if not frame.inline:
            self._flush()
        self.frames.pop()
        self.top = self.frames[-1]
        getattr(self, f"_close_{frame.kind}")(frame)

    def _text(self, text: str | None) -> None:
        if not text:
            return
        if text.isspace():
            self._space()
            return
        text = _INVISIBLE.sub("", _WHITESPACE.sub(" ", text))
        if not text:
            return
        if "\\(" in text or "\\[" in text or "$$" in text:
            self._text_with_tex(text)
        else:
            self.top.buf.append(self._literal(text))
        self.top.broke = False

    def _literal(self, text: str) -> str:
        buf = self.top.buf
        if text[0] in "([:" and buf and buf[-1].endswith("]") and not buf[-1].endswith("\\]") and self.links == 0:
            buf[-1] = f"{buf[-1][:-1]}\\]"
        escaped = _escape(text)
        return re.sub(r"(?<!\\)[\[\]]", r"\\\g<0>", escaped) if self.links else escaped

    def _text_with_tex(self, text: str) -> None:
        at = 0
        for match in _TEX_TEXT.finditer(text):
            if match.start() > at:
                self.top.buf.append(self._literal(text[at : match.start()]))
            tex = match["inline"] or match["display"]
            self.top.buf.append(match["dollars"] or (f"${tex.strip()}$" if match["inline"] else f"$${tex.strip()}$$"))
            at = match.end()
        if at < len(text):
            self.top.buf.append(self._literal(text[at:]))

    def _space(self) -> None:
        buf = self.top.buf
        if buf and not buf[-1][-1:].isspace():
            buf.append(" ")

    def _style(self, style: int, step: int) -> None:
        self.active[style] += step
        if self.top.kind == "heading" and style == _STRONG:
            return
        self.top.buf.append((_ON if step > 0 else _OFF)[style])

    def _active_styles(self) -> int:
        return sum(style for style, count in self.active.items() if count)

    def _line_break(self) -> None:
        if self.top.inline:
            self.top.buf.append(_BREAK)
        elif self.top.broke:
            self._flush()
        else:
            self.top.buf.append(_BREAK)
            self.top.broke = True

    def _boundary(self) -> None:
        """End the current line or paragraph where a block starts or ends."""
        if self.top.inline:
            if self.top.buf and self.top.buf[-1] != _BREAK:
                self.top.buf.append(_BREAK)
        else:
            self._flush()

    def _flush(self) -> None:
        """Close the paragraph being collected in the current container."""
        top = self.top
        if top.buf:
            lines = _lines(resolve_styles("".join(top.buf), top.styles))
            if lines:
                text = "  \n".join(map(_escape_line, lines))
                if self.card and self.card[2] == "p" and "](" not in text:
                    text = f"[{text}]({self.card[1]})"
                    self.card = None
                top.blocks.append(_Block("text", text))
            top.buf = []
        top.broke = False
        top.styles = self._active_styles()

    def _add(self, token: str) -> None:
        """Append finished Markdown such as a link, image or code span."""
        buf = self.top.buf
        if token[0] == "[" and buf and buf[-1].endswith("!"):
            buf[-1] = f"{buf[-1][:-1]}\\!"
        buf.append(token)
        self.top.broke = False

    def _special_span(self, el) -> bool:
        classes = _classes(el).split()
        if "math" in classes and (match := _TEX_SOURCE.fullmatch(el.text_content())):
            display = match["d1"] or match["d2"]
            if display and not self.top.inline:
                self._flush()
                self.top.blocks.append(_Block("math", f"$${display.strip()}$$"))
            else:
                self._add(f"$${display.strip()}$$" if display else f"${(match['i1'] or match['i2']).strip()}$")
            return True
        if "lang" in classes and el.getparent() is not None:
            text = el.text_content().strip().lower()
            return bool(text) and text in (match[1].lower() for match in _WRAPPER_LANGUAGE.finditer(_classes(el.getparent())))
        return False

    def _script_tag(self, el, tag: str) -> None:
        text = (el.text or "").strip()
        if (not text and not len(el)) or (tag == "sup" and text and not len(el) and _ORDINAL.match(text)) or next(el.iterdescendants("a", "img"), None) is not None:
            return
        self.top.buf.append(f"<{tag}>")
        self.closing_tags[el] = f"</{tag}>"

    def _inline_code(self, el) -> bool:
        if not self.top.inline and (el.find(".//pre") is not None or el.find(".//br") is not None or len((el.text or "").strip().splitlines()) > 2):
            self._code_block(el)
            return False
        links = list(el.iterdescendants("a"))
        text = code_text(el)
        if len(links) == 1 and not self.links and "".join(links[0].itertext()).strip() == text.strip() and (url := self._url(links[0])):
            self._add(f"[{code_span(text)}]({url})")
        elif span := code_span(text):
            buf = self.top.buf
            if buf and buf[-1].startswith("`") and buf[-1].endswith("`") and "`" not in text and buf[-1].count("`") == 2:
                buf[-1] = f"{buf[-1][:-1]}{span[1:]}"
            else:
                self._add(span)
        return False

    def _code_block(self, el) -> None:
        self._boundary()
        text = code_text(el)
        if not text:
            return
        if self.top.inline:
            for line in filter(None, map(code_span, text.split("\n"))):
                self.top.buf += (line, _BREAK)
            return
        fence = _fence("\n".join(line for line in text.split("\n") if line.lstrip().startswith("`")), 3)
        self.top.blocks.append(_Block("code", f"{fence}{code_language(el)}\n{text}\n{fence}"))

    def _image(self, el) -> None:
        if is_tracking_pixel(el):
            return
        src = absolute_url(image_source(el), self.base_url)
        if src:
            alt = re.sub(r"[\\\[\]]", r"\\\g<0>", " ".join((el.get("alt") or "").split()))
            self._add(f"![{alt}]({_destination(src)})")

    def _url(self, el) -> str:
        """Destination of a link, or "" when it leads nowhere useful."""
        href = (el.get("href") or "").strip()
        if href in ("", "#", "#!") or href.split(":", 1)[0].strip().lower() in ("javascript", "vbscript", "data"):
            return ""
        base = self.page_url if href.startswith("#") else self.base_url
        return _destination(absolute_url(href, base))

    def _in_page(self, el) -> bool:
        href = (el.get("href") or "").strip()
        page = self.page_url.split("#")[0]
        return href.startswith("#") or bool(page and href.startswith(f"{page}#"))

    def _open_link(self, el) -> bool:
        if el in self.note_refs:
            self._add(f"[^{self.note_refs[el]}]")
            return False
        if el in self.backrefs:
            return False
        if self.links or not (url := self._url(el)):
            return True
        if not self.top.inline and next(el.iterdescendants(*_LINK_BLOCKS), None) is not None:
            text = " ".join(el.text_content().split())
            headings = list(el.iterdescendants(*HEADING_TAGS))
            if len(headings) == 1 and " ".join(headings[0].text_content().split()) == text:
                self.card = (el, url, "heading")
                return True
            if len(text) > 300 or next(el.iterdescendants("pre", "table"), None) is not None:
                self.card = (el, url, "heading" if headings else "p")
                return True
        self._push(el, "link", inline=True, data=url)
        self.links += 1
        return True

    def _close_link(self, frame: _Frame) -> None:
        self.links -= 1
        label = re.sub(r"\s+", " ", "".join(frame.buf))
        visible = _SWITCHES.sub("", label)
        text = visible.strip()
        if self._in_page(frame.el):
            if text.replace("\\", "") in _PERMALINK_SYMBOLS:
                return
            if self.top.kind == "heading":
                if text.lower() in _PERMALINK_WORDS:
                    return
                if not (_matches(_PERMALINK, _classes(frame.el)) and "".join(self.top.buf).strip()):
                    self.top.buf.append(label)
                return
        if not text:
            self._space()
            return
        if visible[0] == " ":
            self._space()
        self._add(f"[{label.strip()}]({frame.data})")
        if visible[-1] == " ":
            self._space()

    def _close_heading(self, frame: _Frame) -> None:
        text = " ".join(_lines(resolve_styles("".join(frame.buf), frame.styles & ~_STRONG)))
        if not text:
            return
        if self.card and self.card[2] == "heading" and "](" not in text:
            text = f"[{text}]({self.card[1]})"
            self.card = (self.card[0], self.card[1], "")
        text = re.sub(r"(^|\s)(#+)$", r"\1\\\2", text)
        self.top.blocks.append(_Block("heading", f"{'#' * int(frame.el.tag[1])} {text}"))

    def _close_quote(self, frame: _Frame) -> None:
        if frame.blocks:
            text = _join(frame.blocks)
            self.top.blocks.append(_Block("quote", "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))))

    def _close_note(self, frame: _Frame) -> None:
        self.top.blocks.append(_Block("note", _indent(f"[^{frame.data}]: {_join(frame.blocks)}", "    ")[4:]))

    def _close_item(self, frame: _Frame) -> None:
        strays = [block for block in frame.blocks if block.kind == "item"]
        text = _join([block for block in frame.blocks if block.kind != "item"], tight=True)
        self.top.blocks.append(_Block("item", _indent(text, "  ")[2:] if self.top.kind != "list" else text, frame.el.get("value") or ""))
        self.top.blocks += strays

    def _close_list(self, frame: _Frame) -> None:
        ordered = frame.el.tag == "ol"
        previous = self.top.blocks[-1].marker if self.top.blocks and self.top.blocks[-1].kind == "list" else ""
        marker = (")" if previous == "." else ".") if ordered else ("*" if previous == "-" else "-")
        count = sum(block.kind == "item" for block in frame.blocks)
        step = -1 if ordered and "reversed" in frame.el.attrib else 1
        number = _integer(frame.el.get("start"), count if step < 0 else 1)
        width = 2
        items: list[str] = []
        notes = [block for block in frame.blocks if block.kind == "note"]
        for block in frame.blocks:
            if block.kind == "note":
                continue
            if block.kind != "item" and items:
                items[-1] += ("\n" if block.kind == "list" and block.marker in "-*" else "\n\n") + _indent(block.text, "  " if not ordered else " " * width)
                continue
            if block.kind == "item":
                number = _integer(block.marker, number)
            bullet = f"{max(0, number)}{marker}" if ordered else marker
            width = len(bullet) + 1
            if block.text:
                items.append(f"{bullet} {_indent(block.text, ' ' * width)[width:]}")
            number += step
        if items:
            self.top.blocks.append(_Block("list", "\n".join(items), marker))
        self.top.blocks += notes

    def _close_cell(self, frame: _Frame) -> None:
        styles = frame.styles & ~_STRONG
        text = "".join(frame.buf)
        if frame.el.tag == "th":
            text = text.replace(_ON[_STRONG], "").replace(_OFF[_STRONG], "")
        text = "<br>".join(_lines(resolve_styles(text, styles))).replace("|", "\\|")
        self.top.rows[-1].append(spanning_cell(frame.el, text))

    def _close_table(self, frame: _Frame) -> None:
        self.top.blocks += frame.blocks
        table = gfm_table(frame.rows)
        if table:
            self.top.blocks.append(_Block("table", table))

    def _find_notes(self) -> tuple[dict, dict, set]:
        """Pair in-page note references with their definitions so both can use GFM footnote syntax."""
        refs, defs, backrefs = {}, {}, set()
        links = self.tree.xpath(".//a[starts-with(@href, '#')][ancestor::sup or .//sup or @data-footnote-ref or @role='doc-noteref']")
        if not links:
            return refs, defs, backrefs
        by_id = {el.get("id"): el for el in self.tree.xpath(".//*[@id]")}
        labels: dict[str, object] = {}
        origins = set()
        for link in links:
            label = link.text_content().strip().strip("[]")
            target = by_id.get(unquote(link.get("href")[1:]))
            if target is None or not _NOTE_LABEL.fullmatch(label):
                continue
            target = next((el for el in (target, *target.iterancestors()) if el.tag in ("li", "p", "div", "aside", "dd")), None)
            if target is None or target in link.iterancestors() or labels.setdefault(label, target) is not target:
                continue
            refs[link] = defs[target] = label
            origins.update(el.get("id") for el in (link, link.getparent(), link.getparent().getparent()) if el is not None and el.get("id"))
        for target in defs:
            in_page = (a for a in target.iterdescendants("a") if (a.get("href") or "").startswith("#"))
            backrefs.update(a for a in in_page if a.get("href")[1:] in origins or a.text_content().strip("\ufe0e\ufe0f ") in ("↩", "↑", "^"))
        return refs, defs, backrefs


def _integer(value: str | None, default: int) -> int:
    try:
        return int(value or "")
    except ValueError:
        return default


def _destination(url: str) -> str:
    """Spell a URL so that it ends where it should inside ``(...)``."""
    url = re.sub(r"[\s<>]", lambda match: f"%{ord(match[0]):02X}" if match[0].isascii() else "%20", url)
    depth = 0
    for char in url:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            break
    return url if depth == 0 else url.replace("(", "%28").replace(")", "%29")
