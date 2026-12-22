from __future__ import annotations

import re
import time
from html import escape

import structlog

from pawgrab.engine.cleaner import EXACT_TITLE

logger = structlog.get_logger()
_MAX_PDF_SIZE = 50 * 1024 * 1024
_MAX_SECONDS = 60
_TEXT_BLOCK = 0
_DEFAULT_TITLE = "PDF Document"
_TOOL_PREFIX = re.compile(r"^microsoft (?:word|powerpoint|excel)\s*-\s*", re.I)
_TOOL_TITLE = re.compile(
    r"(?:untitled|document|presentation|powerpoint presentation|slide|title|book|sheet)\s*\d*|\S*\.\w{2,5}|.*\.(?:docx?|pptx?|xlsx?|indd|qxd|pdf|rtf|odt|tex|dvi)", re.I
)
_MAX_TITLE = 300


def is_pdf_content(content_type: str, url: str) -> bool:
    if content_type and "application/pdf" in content_type.lower():
        return True
    return url.rstrip("/").lower().endswith(".pdf")


def extract_pdf_text(pdf_bytes: bytes) -> tuple[str, str | None]:
    """Extract text from a PDF, with a blank line between paragraphs.
    @return tuple[str, str | None] - text, and why some or all of it is missing
    """
    if len(pdf_bytes) > _MAX_PDF_SIZE:
        return "", f"PDF too large ({len(pdf_bytes)} bytes, max {_MAX_PDF_SIZE})"
    try:
        import fitz
    except ImportError:
        return "", "pymupdf not installed, cannot extract PDF text"
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        return "", f"Failed to open PDF: {exc}"
    paragraphs: list[str] = []
    unreadable: list[str] = []
    stopped = ""
    deadline = time.monotonic() + _MAX_SECONDS
    with doc:
        if doc.needs_pass:
            return "", "PDF is encrypted, cannot extract text"
        for number in range(doc.page_count):
            if time.monotonic() > deadline:
                stopped = f"PDF is too slow to read: stopped after {number} of {doc.page_count} pages"
                break
            try:
                blocks = doc[number].get_text("blocks")
            except Exception as exc:
                logger.warning("pdf_page_failed", page=number + 1, error=str(exc))
                unreadable.append(str(number + 1))
                continue
            for block in blocks:
                lines = [line.strip() for line in block[4].splitlines()] if block[6] == _TEXT_BLOCK else []
                if text := "\n".join(filter(None, lines)):
                    paragraphs.append(text)
    warning = stopped or (f"PDF pages could not be read: {', '.join(unreadable)}" if unreadable else None)
    if not paragraphs:
        return "", warning or "PDF contains no extractable text (possibly scanned/image-only)"
    return "\n\n".join(paragraphs), warning


def pdf_title(pdf_bytes: bytes) -> str:
    """The document's own title, else the largest text on its first page, else ""."""
    try:
        import fitz

        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            title = " ".join(_TOOL_PREFIX.sub("", (doc.metadata or {}).get("title") or "").replace("\0", "").split())
            if re.search(r"\w", title) and not _TOOL_TITLE.fullmatch(title):
                return title[:_MAX_TITLE]
            return _first_heading(doc[0].get_text("dict")["blocks"]) if doc.page_count else ""
    except Exception as exc:
        logger.debug("pdf_title_failed", error=str(exc))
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


def pdf_text_to_html(text: str, title: str = "") -> str:
    """Wrap extracted PDF text in minimal HTML."""
    title = escape(title or _DEFAULT_TITLE)
    body = "\n".join(f"<p>{_with_line_breaks(p)}</p>" for p in text.split("\n\n") if p.strip())
    return f'<html><head><title>{title}</title><meta name="{EXACT_TITLE}" content="{title}"></head><body>\n{body}\n</body></html>'


def _with_line_breaks(paragraph: str) -> str:
    """Escape a paragraph, keeping the breaks after lines that end well short of the margin."""
    lines = paragraph.split("\n")
    margin = max(map(len, lines)) * 0.6
    return "".join(escape(line, quote=False) + ("<br>\n" if len(line) < margin else "\n") for line in lines[:-1]) + escape(lines[-1], quote=False)
