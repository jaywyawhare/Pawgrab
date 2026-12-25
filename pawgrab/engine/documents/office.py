from __future__ import annotations

import io
import re
from html import escape

from pawgrab.engine.documents.base import (
    MAX_CELLS,
    Document,
    Limits,
    Section,
    clean_text,
    emphasis,
    escape_lines,
    escape_text,
    link,
    local_name,
    nested_list,
    notes_html,
    one_line,
    open_zip,
    parse_xml,
    refuse_doctype,
    table_html,
)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_CONTAINERS = frozenset({"sdt", "sdtContent", "ins", "moveTo", "smartTag", "customXml", "AlternateContent", "Choice"})
_SKIPPED = frozenset({"del", "moveFrom", "Fallback", "pPr", "rPr", "instrText", "sectPr", "tblPr", "tblGrid"})
_OFF = ("0", "false", "none", "off")
_MAX_DEPTH = 40


def core_properties(package, attribute: str = "core_properties") -> dict:
    """Title, author and dates of an Office file.
    @param attribute str - where the package keeps them
    """
    try:
        props = getattr(package, attribute)
        info = {key: getattr(props, key, "") for key in ("title", "author", "subject", "keywords", "language")}
        info["author"] = info["author"] or getattr(props, "creator", "")
        for key in ("created", "modified"):
            if value := getattr(props, key):
                info[key] = value.isoformat()
    except Exception:
        return {}
    return {key: clean_text(str(value)) for key, value in info.items() if value}


def checked_office_zip(data: bytes) -> bool:
    """Check an Office container, and tell whether it carries macros."""
    with open_zip(data) as archive:
        refuse_doctype(archive)
        return any(name.lower().endswith("vbaproject.bin") for name in archive.namelist())


def _value(el, path: str) -> str | None:
    found = el.find("/".join(f"{_W}{step}" for step in path.split("/")))
    return found.get(f"{_W}val", "") if found is not None else None


def _is_on(el, path: str) -> bool:
    value = _value(el, path)
    return value is not None and value.lower() not in _OFF


class _WordReader:
    def __init__(self, part, limits: Limits):
        self._part = part
        self._limits = limits
        self._styles = {style.style_id: style.name or "" for style in part.styles if style.style_id}
        self._style_lists = {s.style_id: s.element.find(f"{_W}pPr/{_W}numPr") for s in part.styles if s.style_id}
        self._numbering = self._read_numbering()
        self._notes = self._read_notes()
        self._used_notes: list[str] = []
        self._cells = 0
        self.stopped = False

    def _related_xml(self, kind: str):
        for rel in self._part.rels.values():
            if not rel.is_external and rel.reltype.endswith(f"/{kind}"):
                return parse_xml(rel.target_part.blob)
        return None

    def _read_numbering(self) -> dict[tuple[str, int], str]:
        root = self._related_xml("numbering")
        if root is None:
            return {}
        abstract = {}
        for definition in root.iter(f"{_W}abstractNum"):
            levels = {int(level.get(f"{_W}ilvl", 0)): _value(level, "numFmt") or "bullet" for level in definition.iter(f"{_W}lvl")}
            abstract[definition.get(f"{_W}abstractNumId")] = levels
        return {(num.get(f"{_W}numId"), level): fmt for num in root.iter(f"{_W}num") for level, fmt in abstract.get(_value(num, "abstractNumId"), {}).items()}

    def _read_notes(self) -> dict[str, str]:
        notes = {}
        for kind in ("footnote", "endnote"):
            root = self._related_xml(f"{kind}s")
            for note in root.iter(f"{_W}{kind}") if root is not None else ():
                if note.get(f"{_W}type") in (None, "normal"):
                    notes[f"{kind}{note.get(f'{_W}id')}"] = " ".join("".join(t.text or "" for t in note.iter(f"{_W}t")).split())
        return notes

    def read(self, body) -> str:
        parts = self._blocks(body, 0)
        if self._used_notes:
            parts.append(notes_html(escape(self._notes[key], quote=False) for key in self._used_notes))
        return "\n".join(parts)

    def _blocks(self, parent, depth: int) -> list[str]:
        """HTML blocks of a body, cell or text box."""
        parts: list[str] = []
        items: list[tuple[int, bool, str]] = []

        def end_list() -> None:
            if items:
                parts.append(nested_list(items))
                items.clear()

        for el in self._children(parent, depth):
            if self._limits.expired():
                self.stopped = True
                break
            if local_name(el) == "tbl":
                end_list()
                parts.append(self._table(el, depth + 1))
                continue
            boxes: list = []
            text = self._inline(el, boxes, depth, plain=bool(self._heading(el)))
            if text.replace("<br>", "").strip():
                if level := self._heading(el):
                    end_list()
                    parts.append(f"<h{level}>{text}</h{level}>")
                elif (item := self._list_level(el)) is not None:
                    items.append((*item, text))
                else:
                    end_list()
                    parts.append(f"<p>{text}</p>")
            for box in boxes:
                end_list()
                parts += self._blocks(box, depth + 1)
        end_list()
        return parts

    def _children(self, parent, depth: int):
        """Paragraphs and tables, looking inside content controls and tracked insertions."""
        for el in parent:
            name = local_name(el)
            if name in ("p", "tbl"):
                yield el
            elif name in _CONTAINERS and depth < _MAX_DEPTH:
                yield from self._children(el, depth + 1)

    def _style(self, paragraph) -> str:
        return _value(paragraph, "pPr/pStyle") or ""

    def _heading(self, paragraph) -> int:
        name = self._styles.get(self._style(paragraph), "").lower()
        if name == "title":
            return 1
        if match := re.fullmatch(r"heading ([1-9])", name):
            return min(int(match[1]), 6)
        outline = _value(paragraph, "pPr/outlineLvl") or ""
        return int(outline) + 1 if outline in ("0", "1", "2", "3", "4", "5") else 0

    def _list_level(self, paragraph) -> tuple[int, bool] | None:
        """Depth of a list item and whether its list is numbered."""
        style = self._style(paragraph)
        numbering = paragraph.find(f"{_W}pPr/{_W}numPr")
        inherited = self._style_lists.get(style)
        source = numbering if numbering is not None else inherited
        name = re.fullmatch(r"list (bullet|number)(?: (\d))?", self._styles.get(style, "").lower())
        if source is None:
            return (int(name[2] or 1) - 1, name[1] == "number") if name else None
        number = _value(source, "numId")
        if number is None and inherited is not None:
            number = _value(inherited, "numId")
        if number == "0":
            return None
        depth = _value(source, "ilvl") or "0"
        level = min(int(depth), 8) if depth.isdigit() else 0
        if name and name[2]:
            level = max(level, int(name[2]) - 1)
        fmt = self._numbering.get((number, level), "decimal" if name and name[1] == "number" else "bullet")
        return level, fmt not in ("bullet", "none")

    def _inline(self, el, boxes: list, depth: int, *, plain: bool) -> str:
        """HTML of a paragraph's runs. Text boxes found on the way are added to *boxes*."""
        if depth > _MAX_DEPTH:
            return ""
        parts: list[str] = []
        for child in el:
            name = local_name(child)
            if name in _SKIPPED:
                continue
            if name == "t":
                parts.append(escape_text(child.text or ""))
            elif name == "tab":
                parts.append(" ")
            elif name in ("br", "cr"):
                parts.append("<br>")
            elif name == "noBreakHyphen":
                parts.append("-")
            elif name == "txbxContent":
                boxes.append(child)
            elif name == "docPr":
                if alt := one_line(child.get("descr") or ""):
                    parts.append(f" <em>Image: {escape(alt, quote=False)}</em> ")
            elif name in ("footnoteReference", "endnoteReference"):
                parts.append(self._note(f"{name.removesuffix('Reference')}{child.get(f'{_W}id')}"))
            elif name == "hyperlink":
                rel = self._part.rels.get(child.get(_R_ID))
                parts.append(link(self._inline(child, boxes, depth + 1, plain=plain), rel.target_ref if rel is not None and rel.is_external else None))
            elif name == "r":
                text = self._inline(child, boxes, depth + 1, plain=plain)
                if text.strip() and not plain:
                    text = emphasis(text, bold=_is_on(child, "rPr/b"), italic=_is_on(child, "rPr/i"))
                    text = f"<del>{text}</del>" if _is_on(child, "rPr/strike") else text
                parts.append(text)
            else:
                parts.append(self._inline(child, boxes, depth + 1, plain=plain))
        return "".join(parts)

    def _note(self, key: str) -> str:
        if not self._notes.get(key):
            return ""
        if key not in self._used_notes:
            self._used_notes.append(key)
        return f" [{self._used_notes.index(key) + 1}]"

    def _table(self, table, depth: int) -> str:
        """A table whose merged cells become colspan and rowspan."""
        if depth > _MAX_DEPTH:
            return ""
        rows: list[list[list]] = []
        above: dict[int, list] = {}
        for row in table.iter(f"{_W}tr"):
            if next(row.iterancestors(f"{_W}tbl")) is not table:
                continue
            cells: list[list] = []
            column = 0
            for cell in self._cells_of(row):
                span = _value(cell, "tcPr/gridSpan") or "1"
                span = min(max(int(span), 1), 63) if span.isdigit() else 1
                merge = cell.find(f"{_W}tcPr/{_W}vMerge")
                if merge is not None and merge.get(f"{_W}val") != "restart" and column in above:
                    above[column][1] += 1
                else:
                    self._cells += 1
                    if self._cells > MAX_CELLS or self._limits.expired():
                        self.stopped = True
                        break
                    entry = [span, 1, self._cell_text(cell, depth)]
                    cells.append(entry)
                    above[column] = entry
                column += span
            rows.append(cells)
            if self.stopped:
                break
        parts = ["<table>"]
        for number, cells in enumerate(rows):
            tag = "td" if number else "th"
            spans = [(f' colspan="{c}"' if c > 1 else "") + (f' rowspan="{r}"' if r > 1 else "") for c, r, _ in cells]
            parts.append("<tr>" + "".join(f"<{tag}{attrs}>{text}</{tag}>" for attrs, (_, _, text) in zip(spans, cells, strict=True)) + "</tr>")
        return "\n".join([*parts, "</table>"]) if rows else ""

    def _cells_of(self, row):
        for el in row:
            if local_name(el) == "tc":
                yield el
            elif local_name(el) in _CONTAINERS:
                yield from self._cells_of(el)

    def _cell_text(self, cell, depth: int) -> str:
        texts = []
        for paragraph in cell.iter(f"{_W}p"):
            if next(paragraph.iterancestors("{*}Fallback"), None) is not None:
                continue
            boxes: list = []
            texts.append(self._inline(paragraph, boxes, depth, plain=False))
        return "<br>".join(text for text in texts if text.strip())


def convert_docx(data: bytes, limits: Limits) -> Document:
    """Convert a Word file: headings, lists, tables, links, notes and text boxes."""
    has_macros = checked_office_zip(data)
    from docx.opc.constants import CONTENT_TYPE as CT
    from docx.opc.part import PartFactory
    from docx.package import Package
    from docx.parts.document import DocumentPart

    word = "application/vnd.ms-word."
    template = "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"
    for kind in (CT.WML_DOCUMENT_MAIN, template, f"{word}document.macroEnabled.main+xml", f"{word}template.macroEnabledTemplate.main+xml"):
        PartFactory.part_type_for[kind] = DocumentPart
    part = Package.open(io.BytesIO(data)).main_document_part
    reader = _WordReader(part, limits)
    document = Document(info={**core_properties(part), "has_macros": has_macros})
    document.sections.append(Section(1, reader.read(part.element.body)))
    if reader.stopped:
        document.warnings.append("The document is too large to read whole: the end is missing")
    return document


def _slide_text(frame, *, as_list: bool) -> str:
    """HTML of a slide's text frame."""
    from pptx.text.text import _Run

    lines: list[tuple[int, str]] = []
    for paragraph in frame.paragraphs:
        parts = []
        for el in paragraph._p:
            name = local_name(el)
            if name == "br":
                parts.append("<br>")
            elif name in ("r", "fld"):
                text = escape_text("".join(t.text or "" for t in el.iter("{*}t")))
                if name == "r" and text.strip():
                    run = _Run(el, paragraph)
                    text = link(f"<strong>{text}</strong>" if run.font.bold else text, run.hyperlink.address)
                parts.append(text)
        if text := "".join(parts).strip():
            lines.append((paragraph.level, text))
    if as_list and len(lines) > 1 or any(level for level, _ in lines):
        return nested_list([(level, False, text) for level, text in lines])
    return "\n".join(f"<p>{text}</p>" for _, text in lines)


def _chart_table(chart) -> str:
    """The data behind a chart, one column per series."""
    rows = []
    if chart.has_title and chart.chart_title.has_text_frame:
        rows.append(f"<p><strong>{escape_lines(chart.chart_title.text_frame.text)}</strong></p>")
    for plot in chart.plots:
        categories = [str(category) for category in plot.categories]
        series = [(s.name or "", list(s.values)) for s in plot.series]
        length = max([len(categories), *(len(values) for _, values in series)], default=0)
        if not series or length > 5_000:
            continue
        table = [["", *(escape_lines(name) for name, _ in series)]]
        for i in range(length):
            label = categories[i] if i < len(categories) else str(i + 1)
            table.append([escape_lines(label), *("" if i >= len(v) or v[i] is None else f"{v[i]:.15g}" for _, v in series)])
        rows.append(table_html(table))
    return "\n".join(rows)


def _shape_html(shape, depth: int = 0) -> str:
    if shape.shape_type == 6 and depth < 10:
        return "\n".join(filter(None, (_shape_html(child, depth + 1) for child in shape.shapes)))
    if getattr(shape, "has_table", False) and shape.has_table:
        cells = []
        for row in shape.table.rows:
            cells.append(["" if cell.is_spanned else escape_lines(cell.text_frame.text.replace("\v", "\n")) for cell in row.cells])
        return table_html(cells)
    if getattr(shape, "has_chart", False) and shape.has_chart:
        return _chart_table(shape.chart)
    if shape.has_text_frame:
        return _slide_text(shape.text_frame, as_list=shape.is_placeholder and shape.placeholder_format.type in (2, 7))
    if alt := one_line(shape._element.xpath("string(.//p:cNvPr/@descr)")):
        return f"<p><em>Image: {escape(alt, quote=False)}</em></p>"
    return ""


def convert_pptx(data: bytes, limits: Limits) -> Document:
    """Convert a presentation: one section per slide with its text, tables, chart data and notes."""
    has_macros = checked_office_zip(data)
    from pptx.opc.package import PartFactory
    from pptx.package import Package
    from pptx.parts.presentation import PresentationPart

    for kind in ("ms-powerpoint.slideshow.macroEnabled", "ms-powerpoint.template.macroEnabled", "ms-powerpoint.presentation.macroEnabled"):
        PartFactory.part_type_for[f"application/vnd.{kind}.main+xml"] = PresentationPart
    for kind in ("slideshow", "template", "presentation"):
        PartFactory.part_type_for[f"application/vnd.openxmlformats-officedocument.presentationml.{kind}.main+xml"] = PresentationPart
    part = Package.open(io.BytesIO(data)).presentation_part
    slides = list(part.presentation.slides)
    document = Document(info={**core_properties(part), "has_macros": has_macros, "page_unit": "slide", "page_count": len(slides)})
    failed: list[str] = []
    for number in limits.select(len(slides), "slide", document.warnings):
        if limits.expired():
            document.warnings.append(f"The presentation is too slow to read: stopped before slide {number}")
            break
        slide = slides[number - 1]
        title_shape = slide.shapes.title
        title = one_line(title_shape.text_frame.text) if title_shape is not None else ""
        parts = [f"<h2>{escape(title or f'Slide {number}', quote=False)}</h2>"]
        for shape in sorted(slide.shapes, key=lambda s: (s.top or 0, s.left or 0)):
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            try:
                parts.append(_shape_html(shape))
            except Exception:
                failed.append(str(number))
        if slide.has_notes_slide and (frame := slide.notes_slide.notes_text_frame) is not None and frame.text.strip():
            parts += ["<h3>Notes</h3>", _slide_text(frame, as_list=False)]
        document.sections.append(Section(number, "\n".join(filter(None, parts)), title))
    if failed:
        document.warnings.append(f"Some shapes could not be read on slides {', '.join(dict.fromkeys(failed))}")
    return document
