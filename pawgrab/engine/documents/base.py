from __future__ import annotations

import io
import re
import time
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from html import escape

from lxml import etree
from lxml import html as lxml_html

from pawgrab.engine.documents.detect import MAX_MEMBERS
from pawgrab.utils.text import drop_tags, is_text_charset

MAX_CHARS = 10_000_000
MAX_CELLS = 200_000
MAX_HTML_CHARS = 30_000_000
_MAX_UNZIPPED = 256 * 1024 * 1024
_MAX_RATIO = 200
_RATIO_FLOOR = 10 * 1024 * 1024
_SCAN_CHUNK = 1024 * 1024
_DOCTYPES = tuple("<!DOCTYPE".encode(encoding) for encoding in ("utf-8", "utf-16-le", "utf-16-be"))
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")
_NOT_WESTERN = re.compile(rb"[a-z\xc0-\xff][\x81\x8d\x8f\x90\x9d\xa1-\xac\xae-\xb6\xb8-\xbf][a-z\xc0-\xff]")
_DROPPED_TAGS = ("script", "style", "noscript", "template", "iframe", "object", "embed", "meta", "link", "base", "title")
_XML_DECLARATION = re.compile(r"\s*<\?xml[^>]*>")
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_SAFE_URL = re.compile(r"(?:https?|mailto|tel|ftp):", re.I)


class DocumentError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


@dataclass(slots=True)
class Section:
    number: int
    html: str
    title: str = ""
    ocr: bool = False


@dataclass(slots=True)
class Document:
    sections: list[Section] = field(default_factory=list)
    info: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    verbatim: dict[str, str] = field(default_factory=dict)
    scans: list[tuple[int, bytes]] = field(default_factory=list)
    unread_scans: list[int] = field(default_factory=list)
    incomplete: bool = False


@dataclass(slots=True)
class Limits:
    seconds: float = 60.0
    pages: str | None = None
    max_pages: int = 1000
    ocr: str = "off"
    ocr_engine: str | None = None
    ocr_max_pages: int = 20
    ocr_languages: str = "eng"
    tessdata: str | None = None
    charset: str = ""
    started: float = field(default_factory=time.monotonic)

    def expired(self) -> bool:
        return time.monotonic() - self.started > self.seconds

    def select(self, total: int, unit: str, warnings: list[str]) -> list[int]:
        """Numbers of the pages to read, warning about the ones left out."""
        if self.pages:
            numbers: set[int] = set()
            for part in self.pages.split(","):
                start, dash, end = part.partition("-")
                last = int(end) if end else total if dash else int(start)
                numbers.update(range(int(start), min(last, total) + 1))
            chosen = sorted(numbers)
            if not chosen:
                warnings.append(f"No {unit} matches '{self.pages}': the document has {total}")
        else:
            chosen = list(range(1, total + 1))
        if len(chosen) > self.max_pages:
            warnings.append(f"Only the first {self.max_pages} of {len(chosen)} {unit}s were read")
        return chosen[: self.max_pages]


def clean_text(text: str) -> str:
    """Drop characters that neither HTML nor XML can hold."""
    return _CONTROL.sub("", text)


def one_line(text: str) -> str:
    """Clean text with every run of whitespace turned into one space."""
    return " ".join(clean_text(text).split())


def escape_text(text: str) -> str:
    """Clean text as HTML."""
    return escape(clean_text(text), quote=False)


def emphasis(markup: str, *, bold: bool, italic: bool) -> str:
    """Mark HTML as bold, italic or both."""
    markup = f"<em>{markup}</em>" if italic else markup
    return f"<strong>{markup}</strong>" if bold else markup


def notes_html(notes: Iterable[str]) -> str:
    """The numbered notes of a document as a closing section."""
    items = [f"<p>[{number}] {text}</p>" for number, text in enumerate(notes, 1)]
    return "\n".join(["<h2>Notes</h2>", *items]) if items else ""


def escape_lines(text: str) -> str:
    """Escape text, keeping its line breaks."""
    return "<br>".join(escape(line.strip(), quote=False) for line in clean_text(text).strip().splitlines())


def paragraphs(text: str) -> str:
    """HTML paragraphs from plain text with blank lines between them."""
    parts = re.split(r"\n[ \t]*\n", clean_text(text).replace("\r\n", "\n").replace("\r", "\n"))
    return "\n".join(f"<p>{escape_lines(part)}</p>" for part in parts if part.strip())


def code_block(text: str, language: str = "") -> str:
    """A code block; the leading newline is the one HTML ignores."""
    name = f' class="language-{escape(language)}"' if re.fullmatch(r"[\w+#.-]{1,30}", language) else ""
    return f"<pre><code{name}>{escape(clean_text(text).strip(chr(10)), quote=False)}</code></pre>"


def table_html(rows: Iterable[Iterable[str]]) -> str:
    """An HTML table of already escaped cells, its first row as the header."""
    parts = ["<table>"]
    for number, row in enumerate(rows):
        tag = "td" if number else "th"
        parts.append("<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in row) + "</tr>")
    parts.append("</table>")
    return "\n".join(parts) if len(parts) > 2 else ""


def nested_list(items: list[tuple[int, bool, str]]) -> str:
    """Nested HTML lists from ``(level, ordered, html)`` items."""
    parts: list[str] = []
    stack: list[tuple[int, str]] = []
    for level, ordered, content in items:
        tag = "ol" if ordered else "ul"
        while stack and stack[-1][0] > level:
            parts.append(f"</li></{stack.pop()[1]}>")
        if stack and stack[-1] == (level, tag):
            parts.append("</li>")
        else:
            if stack and stack[-1][0] == level:
                parts.append(f"</li></{stack.pop()[1]}>")
            parts.append(f"<{tag}>")
            stack.append((level, tag))
        parts.append(f"<li>{content}")
    parts.extend(f"</li></{tag}>" for _, tag in reversed(stack))
    return "".join(parts)


def link(text_html: str, url: str | None) -> str:
    """Link *text_html* to an absolute web address, or leave it as it is."""
    if not url or not text_html.strip() or not _SAFE_URL.match(url):
        return text_html
    return f'<a href="{escape(clean_text(url))}">{text_html}</a>'


def fragment(markup: str | bytes) -> str:
    """The body of an HTML page without scripts, styles, event handlers and links that lead nowhere."""
    if not markup or not markup.strip():
        return ""
    if isinstance(markup, str):
        markup = _XML_DECLARATION.sub("", markup, count=1) if _XML_DECLARATION.match(markup) else markup
    try:
        tree = lxml_html.document_fromstring(markup, parser=lxml_html.HTMLParser(huge_tree=True, no_network=True))
    except (etree.ParserError, ValueError):
        return ""
    drop_tags(tree, *_DROPPED_TAGS)
    for el in tree.iter(etree.Element):
        for name in [n for n in el.attrib if n.lower().startswith("on") or n.lower() == "style"]:
            del el.attrib[name]
        for name in ("href", "src", "action", "formaction", _XLINK_HREF, "xlink:href"):
            if name in el.attrib and not _SAFE_URL.match(el.attrib[name].strip()):
                del el.attrib[name]
    body = tree.find("body")
    if body is None:
        return ""
    return escape(body.text or "", quote=False) + "".join(etree.tostring(child, encoding="unicode", method="html") for child in body)


def _legacy_charset(sample: bytes) -> str:
    """Charset of text that is not UTF-8: the Western one unless its letters say otherwise."""
    if sum(byte > 127 for byte in sample) < 0.3 * len(sample) and not _NOT_WESTERN.search(sample):
        return "cp1252"
    from charset_normalizer import from_bytes

    best = from_bytes(sample).best()
    return best.encoding if best else "cp1252"


def decode_as(data: bytes, charset: str) -> str | None:
    """Decode text with the charset it claims, None when that is unknown or contradicts the bytes."""
    if not is_text_charset(charset) or (charset.lower().startswith(("utf-16", "utf-32")) and b"\0" not in data[:_SCAN_CHUNK]):
        return None
    return data.decode(charset, "replace")


def decode_text(data: bytes, warnings: list[str] | None = None, declared: str = "") -> str:
    """Decode text, cutting it at the length limit. @param declared str - charset the file claims, "" when it makes no claim"""
    text = None
    for bom, encoding in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\0\0", "utf-32"), (b"\0\0\xfe\xff", "utf-32"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            text = data.decode(encoding, "replace")
            break
    if text is None and declared and data.isascii():
        text = decode_as(data, declared)
    if text is None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", "replace")
            if len(data) - len(text) < 10 * text.count("\ufffd"):
                text = (decode_as(data, declared) if declared else None) or data.decode(_legacy_charset(data[:_SCAN_CHUNK]), "replace")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
        if warnings is not None:
            warnings.append(f"Only the first {MAX_CHARS} characters were read")
    return text


def open_zip(data: bytes) -> zipfile.ZipFile:
    """Open a ZIP container after checking that it is neither a bomb nor password protected."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError, NotImplementedError) as exc:
        raise DocumentError("unreadable", "The file is damaged: its ZIP container cannot be opened") from exc
    members = archive.infolist()
    if len(members) > MAX_MEMBERS:
        raise DocumentError("too_large", f"The file holds {len(members)} parts, more than the {MAX_MEMBERS} allowed")
    if sum(m.file_size for m in members) > _MAX_UNZIPPED:
        raise DocumentError("too_large", f"The file unpacks to more than {_MAX_UNZIPPED // 1024 // 1024} MB")
    for member in members:
        if member.flag_bits & 0x1:
            raise DocumentError("encrypted", "The document is password protected")
        if member.file_size > _RATIO_FLOOR and member.file_size > _MAX_RATIO * max(member.compress_size, 1):
            raise DocumentError("too_large", "The file is compressed far beyond what a document needs (possible ZIP bomb)")
    return archive


def refuse_doctype(archive: zipfile.ZipFile) -> None:
    """Refuse a container whose XML declares a DOCTYPE, the way in for entity bombs and external entities."""
    for member in archive.infolist():
        if not member.filename.lower().endswith((".xml", ".rels", ".vml")):
            continue
        tail = b""
        with archive.open(member) as part:
            while chunk := part.read(_SCAN_CHUNK):
                window = tail + chunk
                if any(marker in window for marker in _DOCTYPES):
                    raise DocumentError("unreadable", "The file declares an XML DOCTYPE, which office documents never need; refusing to read it")
                tail = chunk[-20:]


def parse_xml(data: bytes):
    """Parse XML without entities, DTDs or network access."""
    try:
        root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=True, remove_comments=True, remove_pis=True))
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise DocumentError("unreadable", "The file is damaged: one of its parts is not valid XML") from exc
    return root


def read_part(archive: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        return archive.read(name)
    except KeyError:
        return None


def local_name(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def read_metadata(root, names: dict[str, str]) -> dict[str, str]:
    """Metadata found under *root*, by key.
    @param names dict - local name of the element that holds each key
    """
    return {key: clean_text(text) for key, name in names.items() if (text := child_text(root, name))}


def child_text(root, name: str) -> str:
    """Text of the first descendant with this local name."""
    el = next(root.iter(f"{{*}}{name}"), None)
    return " ".join("".join(el.itertext()).split()) if el is not None else ""
