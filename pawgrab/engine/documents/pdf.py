from __future__ import annotations

import inspect
import io
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from html import escape

from pawgrab.engine.documents.base import Document, DocumentError, Limits, Section, clean_text, emphasis, escape_lines, escape_text, link, one_line, table_html

_TOOL_PREFIX = re.compile(r"^microsoft (?:word|powerpoint|excel)\s*-\s*", re.I)
_TOOL_TITLE = re.compile(
    r"(?:untitled|document|presentation|powerpoint presentation|slide|title|book|sheet)\s*\d*|\S*\.\w{2,5}|.*\.(?:docx?|pptx?|xlsx?|indd|qxd|pdf|rtf|odt|tex|dvi)", re.I
)
_MAX_TITLE = 300
_BULLET = re.compile(r"^[\u2022\u25cf\u25aa\u25e6\u2023\u2219\u00b7\u25a0\uf0b7\uf0a7]\s*")
_PAGE_NUMBER = re.compile(r"(?:page\s*)?[-\u2013]?\s*(?:\d{1,4}|[ivxl]{1,6})\s*[-\u2013]?(?:\s*(?:of|/)\s*\d{1,4})?", re.I)
_PDF_DATE = re.compile(r"D:(\d{4})(\d\d)?(\d\d)?(\d\d)?(\d\d)?(\d\d)?")
_MARGIN = 0.09
_MIN_CHARS = 20
_MAX_DRAWINGS = 5_000
_HEADING_RATIO = 1.12
_MAX_HEADING_CHARS = 200
_MAX_PIXELS = 25_000_000
_MAX_IMAGE_PIXELS = 100_000_000
_OCR_DPI = 200
_SCAN_SIDE = 2_000
_BOLD, _ITALIC = 16, 2


@dataclass(slots=True)
class _Line:
    text: str
    html: str
    size: float
    box: tuple


@dataclass(slots=True)
class _Page:
    number: int
    height: float = 0.0
    blocks: list[list[_Line]] = field(default_factory=list)
    tables: list[tuple[tuple, str]] = field(default_factory=list)
    ocr: bool = False


def tessdata_folder() -> str | None:
    """Folder of the local OCR engine's language data, None when there is none."""
    try:
        import fitz

        folder = fitz.get_tessdata()
    except Exception:
        return None
    return folder if isinstance(folder, str) and os.path.isdir(folder) else None


def ocr_languages_missing(folder: str, languages: str) -> list[str]:
    return [name for name in languages.split("+") if not os.path.isfile(os.path.join(folder, f"{name}.traineddata"))]


def _text_layer(page, textpage=None) -> list[dict]:
    import fitz

    return page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT, **({"textpage": textpage} if textpage else {}))["blocks"]


def _span_html(span: dict, links: list[tuple]) -> str:
    markup = escape_text(span["text"])
    if not markup.strip():
        return markup
    markup = emphasis(markup, bold=bool(span["flags"] & _BOLD) or "bold" in span["font"].lower(), italic=bool(span["flags"] & _ITALIC))
    x, y = (span["bbox"][0] + span["bbox"][2]) / 2, (span["bbox"][1] + span["bbox"][3]) / 2
    return link(markup, next((url for (x0, y0, x1, y1), url in links if x0 <= x <= x1 and y0 <= y <= y1), None))


def _read_lines(blocks: list[dict], links: list[tuple]) -> list[list[_Line]]:
    read = []
    for block in blocks:
        lines: list[_Line] = []
        for raw in block.get("lines", []):
            text = one_line("".join(span["text"] for span in raw["spans"]))
            if not text:
                continue
            sizes = Counter()
            for span in raw["spans"]:
                sizes[round(span["size"], 1)] += len(span["text"].strip())
            markup = "".join(_span_html(span, links) for span in raw["spans"]).strip()
            previous = lines[-1] if lines else None
            if previous and abs(previous.box[3] - raw["bbox"][3]) < 2 and raw["bbox"][0] >= previous.box[2] - 1:
                lines[-1] = _Line(f"{previous.text} {text}", f"{previous.html} {markup}", previous.size, (*previous.box[:2], *raw["bbox"][2:]))
            else:
                lines.append(_Line(text, markup, sizes.most_common(1)[0][0], tuple(raw["bbox"])))
        if lines:
            read.append(lines)
    return read


def _find_tables(page) -> list[tuple[tuple, str]]:
    """Ruled tables of a page as ``(box, html)``."""
    if len(page.get_cdrawings()) not in range(1, _MAX_DRAWINGS):
        return []
    from fitz import table

    options = {"use_layout": False} if "use_layout" in inspect.signature(table.find_tables).parameters else {}
    found = []
    for item in page.find_tables(**options).tables:
        rows = [[escape_lines(cell or "") for cell in row] for row in item.extract()]
        filled = sum(bool(cell) for row in rows for cell in row)
        if len(rows) >= 2 and len(rows[0]) >= 2 and filled >= 3:
            found.append((tuple(item.bbox), table_html(rows)))
    return found


def _inside(box: tuple, area: tuple) -> bool:
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return area[0] <= x <= area[2] and area[1] <= y <= area[3]


def _is_scan(page, blocks: list[list[_Line]]) -> bool:
    """Whether a page shows something but has next to no usable text."""
    text = "".join(line.text for lines in blocks for line in lines)
    readable = sum(char.isalnum() for char in text)
    if readable >= _MIN_CHARS and text.count("\ufffd") < 0.3 * len(text):
        return False
    return bool(page.get_image_info()) or (not readable and len(page.get_cdrawings()) > 20)


def _dpi(page, wanted: int, max_pixels: float) -> int:
    inches = max(page.rect.width * page.rect.height / 72**2, 0.01)
    return max(min(wanted, int((max_pixels / inches) ** 0.5)), 10)


def _scan_picture(page) -> bytes:
    side = max(page.rect.width, page.rect.height, 1) / 72
    pixmap = page.get_pixmap(dpi=max(min(_dpi(page, _OCR_DPI, _MAX_PIXELS), int(_SCAN_SIDE / side)), 10), alpha=False)
    return pixmap.tobytes("jpeg", jpg_quality=80)


class _PdfReader:
    def __init__(self, doc, limits: Limits, document: Document):
        self._doc = doc
        self._limits = limits
        self._document = document
        self._ocr_count = 0
        self._skipped_ocr: list[int] = []
        self.pages: list[_Page] = []

    def read(self, numbers: list[int]) -> None:
        unreadable: list[int] = []
        without_tables: list[int] = []
        for number in numbers:
            if self._limits.expired():
                self._document.warnings.append(f"The document is too slow to read: stopped after {len(self.pages)} of {len(numbers)} pages")
                break
            try:
                self.pages.append(self._read_page(number, without_tables))
            except Exception:
                unreadable.append(number)
        if unreadable:
            self._document.warnings.append(f"PDF pages could not be read: {_ranges(unreadable)}")
        if without_tables:
            self._document.warnings.append(f"Tables could not be read as tables on pages {_ranges(without_tables)}")
        if self._skipped_ocr:
            self._document.warnings.append(f"OCR stopped at its limit of {self._limits.ocr_max_pages} pages; not read: {_ranges(self._skipped_ocr)}")

    def _read_page(self, number: int, without_tables: list[int]) -> _Page:
        page = self._doc[number - 1]
        links = [(tuple(item["from"]), item["uri"]) for item in page.get_links() if item.get("uri")]
        read = _Page(number, page.rect.height, _read_lines(_text_layer(page), links))
        if self._limits.ocr == "force" or _is_scan(page, read.blocks):
            self._ocr(page, read)
        if not read.ocr:
            try:
                read.tables = _find_tables(page)
            except Exception:
                without_tables.append(number)
        return read

    def _ocr(self, page, read: _Page) -> None:
        """Read a page as a picture, or leave its picture for the vision model."""
        if self._limits.ocr == "off" or not self._limits.ocr_engine:
            if self._limits.ocr != "force" or not read.blocks:
                self._document.unread_scans.append(read.number)
            return
        if self._ocr_count >= self._limits.ocr_max_pages:
            self._skipped_ocr.append(read.number)
            return
        self._ocr_count += 1
        if self._limits.ocr_engine == "llm":
            self._document.scans.append((read.number, _scan_picture(page)))
            return
        dpi = _dpi(page, _OCR_DPI, _MAX_PIXELS)
        textpage = page.get_textpage_ocr(language=self._limits.ocr_languages, dpi=dpi, full=True, tessdata=self._limits.tessdata)
        read.blocks = _read_lines(_text_layer(page, textpage), [])
        read.ocr = True


def _ranges(numbers: list[int]) -> str:
    """Page numbers with runs shortened, such as "1-3, 7"."""
    runs: list[list[int]] = []
    for number in numbers:
        if runs and runs[-1][1] == number - 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def _marginal(line: _Line, page: _Page) -> bool:
    return line.box[3] < page.height * _MARGIN or line.box[1] > page.height * (1 - _MARGIN)


def _drop_running_lines(pages: list[_Page]) -> None:
    """Remove page numbers, and headers and footers after their first copy."""

    def key(line: _Line) -> str:
        return re.sub(r"\d+", "#", line.text)

    counts = Counter(k for page in pages for k in {key(line) for lines in page.blocks for line in lines if _marginal(line, page)})
    repeated = {k for k, count in counts.items() if count >= max(3, len(pages) * 0.4)}
    seen: set[str] = set()
    for page in pages:
        for lines in page.blocks:
            kept = []
            for line in lines:
                if _marginal(line, page):
                    name = key(line)
                    if _PAGE_NUMBER.fullmatch(line.text) and (len(pages) > 1 or page.number > 1):
                        continue
                    if name in repeated:
                        if name in seen:
                            continue
                        seen.add(name)
                kept.append(line)
            lines[:] = kept
        page.blocks = [lines for lines in page.blocks if lines]


def _heading_sizes(pages: list[_Page]) -> tuple[float, dict[float, int]]:
    """The body text's size, and the heading level of each clearly larger one."""
    sizes = Counter()
    for page in pages:
        for line in (line for lines in page.blocks if not page.ocr for line in lines):
            sizes[line.size] += len(line.text)
    if not sizes:
        return 0.0, {}
    body = sizes.most_common(1)[0][0]
    larger = sorted((size for size in sizes if size > body * _HEADING_RATIO), reverse=True)
    levels: dict[float, int] = {}
    level, previous = 0, 0.0
    for size in larger:
        if not previous or size < previous * 0.95:
            level, previous = level + 1, size
        levels[size] = min(level, 6)
    return body, levels


def _normal(text: str) -> str:
    return "".join(filter(str.isalnum, text.lower()))


def _join_lines(lines: list[_Line], margin: float) -> str:
    """Join the lines of a paragraph, mending hyphens and keeping breaks after lines that end well short of the margin."""
    markup = ""
    for i, line in enumerate(lines):
        if not i:
            markup = line.html
        elif re.search(r"[a-z]-(?:</\w+>)*$", markup) and lines[i - 1].text[-1:] == "-" and line.text[:1].islower() and not re.match(r"\w+-", line.text):
            markup = re.sub(r"-((?:</\w+>)*)$", r"\1", markup) + line.html
        else:
            markup += (" " if len(lines[i - 1].text) >= margin else "<br>") + line.html
    return re.sub(r"</(strong|em)>( ?)<\1>", r"\2", markup)


def _block_html(lines: list[_Line], levels: dict[float, int], outline: dict[str, int]) -> str:
    text = " ".join(line.text for line in lines)
    plain = escape(text, quote=False)
    level = outline.get(_normal(text)) or (levels.get(lines[0].size, 0) if all(line.size in levels for line in lines) else 0)
    if level and len(text) <= _MAX_HEADING_CHARS and any(char.isalpha() for char in text):
        return f"<h{level}>{plain}</h{level}>"
    if level_first := outline.get(_normal(lines[0].text)):
        rest = _block_html(lines[1:], levels, outline) if len(lines) > 1 else ""
        return f"<h{level_first}>{escape(lines[0].text, quote=False)}</h{level_first}>\n{rest}"
    margin = max(len(line.text) for line in lines) * 0.6
    if not any(_BULLET.match(line.text) for line in lines):
        return f"<p>{_join_lines(lines, margin)}</p>"
    items: list[list[_Line]] = []
    lead: list[_Line] = []
    for line in lines:
        if _BULLET.match(line.text):
            items.append([line])
        else:
            (items[-1] if items else lead).append(line)
    entries = []
    for item in items:
        markup = _join_lines(item, 0)
        entries.append(re.sub(r"^((?:<\w+[^>]*>)*)[^\w\s<&(\[\"']\s*((?:</\w+>)*)\s*", r"\1\2", markup, count=1))
    start = f"<p>{_join_lines(lead, margin)}</p>" if lead else ""
    return f"{start}<ul>{''.join(f'<li>{entry}</li>' for entry in entries if entry.strip())}</ul>"


def _page_html(page: _Page, levels: dict[float, int], outline: dict[str, int]) -> str:
    """HTML of a page with each table put where it stands."""
    pending = sorted(page.tables, key=lambda t: t[0][1])
    parts: list[str] = []
    for lines in page.blocks:
        lines = [line for line in lines if not any(_inside(line.box, box) for box, _ in pending + page.tables)]
        if not lines:
            continue
        while pending and pending[0][0][1] < lines[0].box[1] and pending[0][0][0] < lines[-1].box[2]:
            parts.append(pending.pop(0)[1])
        parts.append(_block_html(lines, {} if page.ocr else levels, outline))
    parts += [markup for _, markup in pending]
    return re.sub(r"</ul>\n<ul>", "", "\n".join(parts))


def _pdf_date(value: str) -> str:
    match = _PDF_DATE.match(value or "")
    if not match:
        return ""
    year, month, day, hour, minute, second = (part or "" for part in match.groups())
    date = "-".join(filter(None, (year, month, day)))
    return f"{date}T{hour}:{minute}:{second or '00'}" if hour and minute else date


def _pdf_info(doc) -> dict:
    metadata = doc.metadata or {}
    info = {key: one_line(metadata.get(key) or "") for key in ("author", "subject", "keywords")}
    info |= {"title": document_title(doc), "created": _pdf_date(metadata.get("creationDate")), "modified": _pdf_date(metadata.get("modDate"))}
    return {key: value for key, value in info.items() if value}


def document_title(doc) -> str:
    """The document's own title, else the largest text on its first page, else ""."""
    title = " ".join(_TOOL_PREFIX.sub("", clean_text((doc.metadata or {}).get("title") or "")).split())
    if re.search(r"\w", title) and not _TOOL_TITLE.fullmatch(title):
        return title[:_MAX_TITLE]
    try:
        return _first_heading(_text_layer(doc[0])) if doc.page_count else ""
    except Exception:
        return ""


def _first_heading(blocks: list[dict]) -> str:
    """The first lines set in the page's largest type, if clearly larger than its body text."""
    lines: list[tuple[int, float, str]] = []
    for number, block in enumerate(blocks):
        for line in block.get("lines", []):
            text = " ".join("".join(span["text"] for span in line["spans"]).split())
            if tuple(line["dir"]) == (1.0, 0.0) and sum(map(str.isalpha, text)) >= 3:
                lines.append((number, max(span["size"] for span in line["spans"]), text))
    if not lines:
        return ""
    largest = max(size for _, size, _ in lines)
    sizes = sorted(size for _, size, text in lines for _ in text)
    if largest < 1.15 * sizes[len(sizes) // 2]:
        return ""
    first = next(i for i, line in enumerate(lines) if line[1] == largest)
    heading = [lines[first][2]]
    for number, size, text in lines[first + 1 :]:
        if number != lines[first][0] or size < 0.95 * largest:
            break
        heading.append(text)
    title = " ".join(heading)
    return title if len(title) <= _MAX_TITLE else ""


def convert_pdf(data: bytes, limits: Limits) -> Document:
    """Convert a PDF, one section per page: headings, paragraphs, lists, links and ruled tables."""
    import fitz

    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise DocumentError("unreadable", "The PDF is damaged and cannot be opened") from exc
    with doc:
        if doc.needs_pass:
            raise DocumentError("encrypted", "The PDF is password protected")
        document = Document(info={**_pdf_info(doc), "page_unit": "page", "page_count": doc.page_count})
        try:
            outline = {_normal(title): min(level, 6) for level, title, _ in doc.get_toc() if _normal(title)}
        except Exception:
            outline = {}
        reader = _PdfReader(doc, limits, document)
        reader.read(limits.select(doc.page_count, "page", document.warnings))
    _drop_running_lines(reader.pages)
    _, levels = _heading_sizes(reader.pages)
    document.sections = [Section(page.number, _page_html(page, levels, outline), ocr=page.ocr) for page in reader.pages]
    return document


def _as_png(data: bytes) -> bytes:
    """Decode a picture MuPDF cannot open."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        _check_pixels(*image.size)
        out = io.BytesIO()
        image.convert("RGB").save(out, "PNG")
    return out.getvalue()


def _check_pixels(width: int, height: int) -> None:
    if width * height > _MAX_IMAGE_PIXELS:
        raise DocumentError("too_large", f"The image is too large: {width}x{height} pixels")


def convert_image(data: bytes, limits: Limits) -> Document:
    """Read the text in a picture by OCR, one section per frame."""
    import fitz

    if data[:4] == b"RIFF" or data[4:8] == b"ftyp":
        try:
            data = _as_png(data)
        except ImportError as exc:
            raise DocumentError("missing", "Reading WebP and AVIF pictures needs the optional package 'pillow'. Install it with: pip install 'pawgrab[documents]'") from exc
        except OSError as exc:
            raise DocumentError("unreadable", "The image is damaged and cannot be opened") from exc
    try:
        doc = fitz.open(stream=data)
        picture = doc[0].get_image_info()[0]
    except Exception as exc:
        raise DocumentError("unreadable", "The image is damaged and cannot be opened") from exc
    with doc:
        _check_pixels(picture["width"], picture["height"])
        document = Document(info={"width": picture["width"], "height": picture["height"], "page_unit": "page", "page_count": doc.page_count})
        reader = _PdfReader(doc, limits, document)
        reader.read(limits.select(doc.page_count, "page", document.warnings))
    document.sections = [Section(page.number, _page_html(page, {}, {}), ocr=page.ocr) for page in reader.pages]
    return document
