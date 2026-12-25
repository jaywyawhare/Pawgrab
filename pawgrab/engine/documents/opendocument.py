from __future__ import annotations

import zipfile
from html import escape

from lxml import etree

from pawgrab.engine.documents.base import (
    MAX_CELLS,
    Document,
    DocumentError,
    Limits,
    Section,
    emphasis,
    escape_text,
    link,
    local_name,
    nested_list,
    notes_html,
    one_line,
    open_zip,
    parse_xml,
    read_metadata,
    read_part,
    refuse_doctype,
)
from pawgrab.engine.documents.sheets import Grid

_MAX_DEPTH = 60
_MAX_REPEAT_COLUMNS = 1024
_WRAPPERS = frozenset(
    {"section", "index-body", "table-of-content", "frame", "text-box", "g", "page", "custom-shape", "table-header-rows", "table-rows", "table-row-group", "image"}
)
_SKIPPED = frozenset({"tracked-changes", "annotation", "sequence-decls", "forms", "note", "notes", "event-listeners", "bookmark"})


def _attr(el, name: str, default: str = "") -> str:
    return next((value for key, value in el.attrib.items() if etree.QName(key).localname == name), default)


def _repeat(el, name: str) -> int:
    value = _attr(el, name, "1")
    return max(int(value), 1) if value.isdigit() else 1


class _Reader:
    def __init__(self, root, limits: Limits):
        self._limits = limits
        self.notes: list[str] = []
        self.grid = Grid(limits)
        self._bold, self._italic, self._ordered = set(), set(), set()
        for style in root.iter("{*}style"):
            for props in style.iterchildren("{*}text-properties"):
                if _attr(props, "font-weight") == "bold":
                    self._bold.add(_attr(style, "name"))
                if _attr(props, "font-style") == "italic":
                    self._italic.add(_attr(style, "name"))
        for style in root.iter("{*}list-style"):
            if next(iter(style.iterchildren("{*}list-level-style-number")), None) is not None:
                self._ordered.add(_attr(style, "name"))

    def blocks(self, parent, depth: int = 0) -> str:
        parts: list[str] = []
        for el in parent:
            if depth > _MAX_DEPTH or self._limits.expired():
                break
            name = local_name(el)
            if name == "h":
                level = min(_repeat(el, "outline-level"), 6)
                if text := self._inline(el, depth, plain=True).strip():
                    parts.append(f"<h{level}>{text}</h{level}>")
            elif name == "p":
                if text := self._inline(el, depth).strip():
                    parts.append(f"<p>{text}</p>")
                parts += [self.blocks(box, depth + 1) for box in el.iter("{*}text-box") if next(box.iterancestors("{*}p"), None) is el]
            elif name == "list":
                items: list[tuple[int, bool, str]] = []
                self._list(el, 0, _attr(el, "style-name") in self._ordered, items, depth)
                parts.append(nested_list(items))
            elif name == "table":
                parts.append(self.grid.html(self.rows(el)))
            elif name in _WRAPPERS:
                parts.append(self.blocks(el, depth + 1))
        return "\n".join(filter(None, parts))

    def _list(self, el, level: int, ordered: bool, items: list, depth: int) -> None:
        if level > 20:
            return
        for item in el.iterchildren("{*}list-item", "{*}list-header"):
            texts = [self._inline(child, depth) for child in item if local_name(child) in ("p", "h")]
            if text := "<br>".join(filter(str.strip, texts)):
                items.append((level, ordered, text))
            for nested in item.iterchildren("{*}list"):
                self._list(nested, level + 1, _attr(nested, "style-name") in self._ordered if _attr(nested, "style-name") else ordered, items, depth)

    def rows(self, table):
        """Rows of a table, with the empty padding of repeated cells and rows left out."""
        for row in table.iter("{*}table-row"):
            if next(row.iterancestors("{*}table")) is not table:
                continue
            cells: list[str] = []
            for cell in row.iterchildren("{*}table-cell", "{*}covered-table-cell"):
                text = "<br>".join(filter(None, (self._inline(p, 0).strip() for p in cell.iter("{*}p", "{*}h"))))
                repeat = _repeat(cell, "number-columns-repeated")
                cells += [text] * min(repeat, _MAX_REPEAT_COLUMNS)
            while cells and not cells[-1]:
                cells.pop()
            for _ in range(min(_repeat(row, "number-rows-repeated"), MAX_CELLS) if cells else 0):
                yield list(cells)

    def _inline(self, el, depth: int, *, plain: bool = False) -> str:
        if depth > _MAX_DEPTH:
            return ""
        parts = [escape_text(el.text or "")]
        for child in el:
            name = local_name(child)
            if name == "s":
                parts.append(" " * min(_repeat(child, "c"), 100))
            elif name == "tab":
                parts.append(" ")
            elif name == "line-break":
                parts.append("<br>")
            elif name == "a":
                parts.append(link(self._inline(child, depth + 1, plain=plain), _attr(child, "href")))
            elif name == "note":
                body = next(child.iterchildren("{*}note-body"), None)
                if body is not None:
                    self.notes.append(" ".join(self._inline(p, depth + 1) for p in body.iter("{*}p")))
                    parts.append(f" [{len(self.notes)}]")
            elif name not in _SKIPPED and name not in _WRAPPERS:
                text = self._inline(child, depth + 1, plain=plain)
                if name == "span" and text.strip() and not plain:
                    style = _attr(child, "style-name")
                    text = emphasis(text, bold=style in self._bold, italic=style in self._italic)
                parts.append(text)
            parts.append(escape_text(child.tail or ""))
        return "".join(parts)


def _metadata(archive: zipfile.ZipFile) -> dict:
    data = read_part(archive, "meta.xml")
    if not data:
        return {}
    names = {"title": "title", "author": "creator", "subject": "subject", "keywords": "keyword", "language": "language", "created": "creation-date", "modified": "date"}
    return read_metadata(parse_xml(data), names)


def convert_opendocument(data: bytes, limits: Limits) -> Document:
    """Convert an OpenDocument text, spreadsheet or presentation."""
    with open_zip(data) as archive:
        refuse_doctype(archive)
        if b"encryption-data" in (read_part(archive, "META-INF/manifest.xml") or b""):
            raise DocumentError("encrypted", "The document is password protected")
        content = read_part(archive, "content.xml")
        if content is None:
            raise DocumentError("unreadable", "The file is damaged: it has no content.xml")
        root = parse_xml(content)
        info = _metadata(archive)
        info["has_macros"] = any(name.startswith("Basic/") and name.endswith(".xml") for name in archive.namelist())
    body = next(root.iter("{*}body"), None)
    main = next(iter(body), None) if body is not None else None
    if main is None:
        raise DocumentError("unreadable", "The file is damaged: it has no body")
    reader = _Reader(root, limits)
    document = Document(info=info)
    if local_name(main) == "text":
        document.sections.append(Section(1, "\n".join(filter(None, (reader.blocks(main), notes_html(reader.notes))))))
    else:
        tag, unit = ("table", "sheet") if local_name(main) == "spreadsheet" else ("page", "slide")
        pages = list(main.iterchildren(f"{{*}}{tag}"))
        info.update(page_unit=unit, page_count=len(pages))
        for number in limits.select(len(pages), unit, document.warnings):
            page = pages[number - 1]
            title = one_line(_attr(page, "name"))
            parts = [f"<h2>{escape(title or f'{unit.capitalize()} {number}', quote=False)}</h2>"]
            if unit == "sheet":
                parts.append(reader.grid.html(reader.rows(page)))
            else:
                parts.append(reader.blocks(page))
                notes = next(page.iterchildren("{*}notes"), None)
                if notes is not None and (text := reader.blocks(notes)):
                    parts += ["<h3>Notes</h3>", text]
            document.sections.append(Section(number, "\n".join(filter(None, parts)), title))
    if limits.expired() or reader.grid.stopped:
        document.warnings.append("The document is too large to read whole: some of it is missing")
    return document
