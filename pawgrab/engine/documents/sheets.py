from __future__ import annotations

import csv
import datetime
import io
import re
from html import escape

from pawgrab.engine.documents.base import MAX_CELLS, Document, DocumentError, Limits, Section, clean_text, decode_text, escape_lines, one_line, open_zip, table_html
from pawgrab.engine.documents.office import checked_office_zip, core_properties

_DELIMITERS = ",;\t|"
_UNCOMPUTED = re.compile(rb"</(?:\w+:)?f>\s*(?:<(?:\w+:)?v\s*/>|<(?:\w+:)?v>\s*</(?:\w+:)?v>)?\s*</(?:\w+:)?c>|<(?:\w+:)?f\s*/>\s*</(?:\w+:)?c>")
_SCANNED_SHEET_BYTES = 50 * 1024 * 1024


class Grid:
    def __init__(self, limits: Limits):
        self._limits = limits
        self._cells = 0
        self._ticks = 0
        self.stopped = False

    def html(self, rows) -> str:
        """A table of the rows that hold anything, without the empty columns around them."""
        kept: list[list[str]] = []
        for row in rows:
            self._ticks += 1
            if self._ticks % 1000 == 0 and self._limits.expired():
                self.stopped = True
                break
            while row and not row[-1]:
                row.pop()
            if not row:
                continue
            self._cells += len(row)
            if self._cells > MAX_CELLS:
                self.stopped = True
                break
            kept.append(row)
        if not kept:
            return ""
        first = min(next(i for i, cell in enumerate(row) if cell) for row in kept)
        width = max(map(len, kept))
        if (width - first) * len(kept) > MAX_CELLS * 5:
            return table_html([cell for cell in row if cell] for row in kept)
        return table_html([*row[first:], *[""] * (width - len(row))] for row in kept)


def cell_text(value, number_format: str = "") -> str:
    """Escaped text of a spreadsheet value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float | int):
        if number_format.endswith("%"):
            return f"{value * 100:.10g}%"
        return f"{value:.15g}" if isinstance(value, float) else str(value)
    if isinstance(value, datetime.datetime):
        return value.date().isoformat() if value.time() == datetime.time() else value.isoformat(" ")
    return escape_lines(str(value))


def _add_sheet(document: Document, number: int, name: str, rows, grid: Grid) -> None:
    name = one_line(name)
    document.sections.append(Section(number, f"<h2>{escape(name, quote=False)}</h2>\n{grid.html(rows)}", name))


def _finish(document: Document, grid: Grid) -> Document:
    if grid.stopped:
        document.warnings.append(f"The file is too large to read whole: rows are missing after about {MAX_CELLS} cells")
    return document


def _has_uncomputed_formulas(data: bytes) -> bool:
    with open_zip(data) as archive:
        for member in archive.infolist():
            if member.filename.startswith("xl/worksheets/") and member.file_size <= _SCANNED_SHEET_BYTES and _UNCOMPUTED.search(archive.read(member)):
                return True
    return False


def convert_xlsx(data: bytes, limits: Limits) -> Document:
    """Convert a workbook: one section per sheet, with the values its formulas last produced."""
    has_macros = checked_office_zip(data)
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    sheets = book.worksheets
    info = core_properties(book, "properties")
    document = Document(info={**info, "has_macros": has_macros, "page_unit": "sheet", "page_count": len(sheets)})
    grid = Grid(limits)
    for number in limits.select(len(sheets), "sheet", document.warnings):
        sheet = sheets[number - 1]
        sheet.reset_dimensions()
        rows = ([cell_text(c.value, c.number_format if isinstance(c.value, float | int) else "") for c in row] for row in sheet.iter_rows())
        _add_sheet(document, number, sheet.title, rows, grid)
        if grid.stopped:
            break
    if _has_uncomputed_formulas(data):
        document.warnings.append("Some formulas have no saved result and are left blank: open and save the workbook in a spreadsheet program first")
    return _finish(document, grid)


def convert_xls(data: bytes, limits: Limits) -> Document:
    """Convert a legacy workbook."""
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True, logfile=io.StringIO())
    except xlrd.XLRDError as exc:
        if "encrypted" in str(exc).lower():
            raise DocumentError("encrypted", "The workbook is password protected") from exc
        raise DocumentError("unreadable", "The workbook is damaged or is not an Excel 97-2003 file") from exc

    def values(sheet):
        for r in range(sheet.nrows):
            row = []
            for cell in sheet.row(r):
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        value = xlrd.xldate_as_datetime(value, book.datemode)
                    except (xlrd.XLDateError, OverflowError, ValueError):
                        pass
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    value = bool(value)
                elif cell.ctype == xlrd.XL_CELL_ERROR:
                    value = xlrd.error_text_from_code.get(value, "#ERROR")
                row.append(cell_text(value))
            yield row

    info = {"author": clean_text(book.user_name).strip()} if book.user_name else {}
    document = Document(info={**info, "page_unit": "sheet", "page_count": book.nsheets})
    grid = Grid(limits)
    for number in limits.select(book.nsheets, "sheet", document.warnings):
        sheet = book.sheet_by_index(number - 1)
        _add_sheet(document, number, sheet.name, values(sheet), grid)
        book.unload_sheet(number - 1)
        if grid.stopped:
            break
    return _finish(document, grid)


def _delimiter(text: str) -> str:
    """The delimiter that splits the first lines most evenly."""
    lines = [line for line in text[:20_000].splitlines()[:20] if line.strip()]

    def score(delimiter: str) -> tuple[int, int]:
        widths = [len(row) for row in csv.reader(lines, delimiter=delimiter)]
        usual = max(set(widths), key=widths.count)
        return (widths.count(usual) if usual > 1 else 0, usual)

    return max(_DELIMITERS, key=score) if lines else ","


def convert_csv(data: bytes, limits: Limits, *, delimiter: str | None = None) -> Document:
    """Convert delimited text to one table."""
    document = Document()
    text = clean_text(decode_text(data, document.warnings, limits.charset).lstrip("\ufeff"))
    csv.field_size_limit(max(csv.field_size_limit(), len(text) + 1))
    grid = Grid(limits)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter or _delimiter(text))
    document.sections.append(Section(1, grid.html([escape_lines(cell) for cell in row] for row in reader)))
    return _finish(document, grid)
