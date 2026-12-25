from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

_OOXML = "application/vnd.openxmlformats-officedocument."
_OPENDOC = "application/vnd.oasis.opendocument."
MAX_MEMBERS = 10_000
_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".gif", ".bmp", ".jp2", ".webp", ".avif")
_IMAGE_MIMES = ("image/png", "image/jpeg", "image/tiff", "image/gif", "image/bmp", "image/jp2", "image/webp", "image/avif")


@dataclass(frozen=True, slots=True)
class Format:
    extensions: tuple[str, ...]
    mimes: tuple[str, ...]
    module: str = ""
    package: str = ""


FORMATS = {
    "pdf": Format((".pdf",), ("application/pdf",), "fitz", "pymupdf"),
    "docx": Format((".docx", ".docm", ".dotx"), (f"{_OOXML}wordprocessingml.document",), "docx", "python-docx"),
    "xlsx": Format((".xlsx", ".xlsm", ".xltx"), (f"{_OOXML}spreadsheetml.sheet",), "openpyxl", "openpyxl"),
    "xls": Format((".xls",), ("application/vnd.ms-excel",), "xlrd", "xlrd"),
    "pptx": Format((".pptx", ".pptm", ".ppsx", ".potx"), (f"{_OOXML}presentationml.presentation",), "pptx", "python-pptx"),
    "odt": Format((".odt",), (f"{_OPENDOC}text",)),
    "ods": Format((".ods",), (f"{_OPENDOC}spreadsheet",)),
    "odp": Format((".odp",), (f"{_OPENDOC}presentation",)),
    "epub": Format((".epub",), ("application/epub+zip",)),
    "rtf": Format((".rtf",), ("application/rtf", "text/rtf")),
    "csv": Format((".csv",), ("text/csv", "application/csv")),
    "tsv": Format((".tsv", ".tab"), ("text/tab-separated-values",)),
    "markdown": Format((".md", ".markdown"), ("text/markdown", "text/x-markdown"), "markdown_it", "markdown-it-py"),
    "html": Format((".html", ".htm", ".xhtml"), ("text/html", "application/xhtml+xml")),
    "json": Format((".json",), ("application/json",)),
    "ipynb": Format((".ipynb",), ("application/x-ipynb+json",), "markdown_it", "markdown-it-py"),
    "xml": Format((".xml",), ("application/xml", "text/xml")),
    "eml": Format((".eml",), ("message/rfc822",)),
    "text": Format((".txt", ".text", ".log"), ("text/plain",)),
    "image": Format(_IMAGE_EXTENSIONS, _IMAGE_MIMES, "fitz", "pymupdf"),
}
DOCUMENT_EXTENSIONS = frozenset(extension for name, fmt in FORMATS.items() if name != "image" for extension in fmt.extensions)
_TEXT_FORMATS = ("csv", "tsv", "markdown", "html", "json", "ipynb", "xml", "eml", "text")
_SERVED_AS_TEXT = {mime: name for name in ("csv", "tsv", "markdown", "json", "ipynb", "eml", "text") for mime in FORMATS[name].mimes}
_OPENDOC_KINDS = {"text": "odt", "spreadsheet": "ods", "presentation": "odp"}
_OLE_STREAMS = (("EncryptedPackage", "encrypted"), ("WordDocument", "doc"), ("Workbook", "xls"), ("PowerPoint Document", "ppt"), ("Book", "xls"))
_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"II*\0", b"MM\0*", b"\0\0\0\x0cjP  \r\n\x87\n", b"\xff\x4f\xff\x51")
_PDF_START = re.compile(rb"(?:\xef\xbb\xbf)?\s*%PDF-")
_TEXT_BOMS = (b"\xff\xfe", b"\xfe\xff")
_HTML_START = re.compile(r"\s*(?:<\?xml[^>]*>\s*)?(?:<!--(?:(?!-->).)*-->\s*)*<(?:!doctype\s+html|html[\s>])", re.I | re.S)
_MAIL_HEADER = re.compile(r"^(?:from|to|subject|date|received|message-id|mime-version|return-path|delivered-to):", re.I | re.M)


def _sniff_zip(data: bytes) -> str | None:
    """Format of a ZIP container, "" when it is not a document this module knows."""
    if data.count(b"PK\x01\x02") > MAX_MEMBERS:
        return ""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            for name in ("mimetype", "[Content_Types].xml"):
                if name not in names or archive.getinfo(name).file_size > 5_000_000 or archive.getinfo(name).flag_bits & 0x1:
                    continue
                head = archive.read(name)
                if name == "mimetype":
                    mime = head.decode("ascii", "ignore").strip()
                    if mime == "application/epub+zip":
                        return "epub"
                    if mime.startswith(_OPENDOC):
                        return _OPENDOC_KINDS.get(mime.removeprefix(_OPENDOC).removesuffix("-template"), "")
                elif match := re.search(rb"(wordprocessingml|ms-word|spreadsheetml|ms-excel|presentationml|ms-powerpoint)[.\w-]*\.main\+(xml)", head, re.I):
                    kind = match[1].lower()
                    return "docx" if b"word" in kind else "xlsx" if kind in (b"spreadsheetml", b"ms-excel") else "pptx"
    except (zipfile.BadZipFile, ValueError, NotImplementedError, RuntimeError, OSError):
        pass
    return ""


def sniff_binary(data: bytes) -> str | None:
    """Format of binary content by its signature: None for text, "" for binary data of no known format."""
    if _PDF_START.match(data):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return _sniff_zip(data)
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return next((kind for name, kind in _OLE_STREAMS if name.encode("utf-16-le") in data), "")
    if data.startswith(b"{\\rtf"):
        return "rtf"
    if data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP") or data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image"
    if data.startswith(b"BM") and data[6:10] == b"\0\0\0\0":
        return "image"
    if b"%PDF-" in data[:1024] and b"startxref" in data[-2048:]:
        return "pdf"
    if b"\0" in data[:8192] and not data.startswith(_TEXT_BOMS):
        return ""
    return None


def _hinted(filename: str, content_type: str) -> str:
    """Format a name or MIME type claims, "" when neither says."""
    name = filename.lower()
    for fmt, spec in FORMATS.items():
        if name.endswith(spec.extensions):
            return fmt
    mime = content_type.split(";")[0].strip().lower()
    return next((fmt for fmt, spec in FORMATS.items() if mime in spec.mimes), "json" if mime.endswith("+json") else "")


def detect(data: bytes, filename: str = "", content_type: str = "") -> str:
    """Format of a file from its content, using the name and MIME type only to tell text formats apart.
    @return str - a key of FORMATS, "encrypted", "doc", "ppt", or "" when unknown
    """
    found = sniff_binary(data)
    if found is not None:
        return found
    head = data[:65536].decode("utf-16" if data.startswith(_TEXT_BOMS) else "utf-8", "replace").lstrip("\ufeff")
    hint = _hinted(filename, content_type)
    if _HTML_START.match(head) and hint not in ("markdown", "xml"):
        return "html"
    if head.lstrip()[:1] in ("{", "[") and hint not in ("markdown", "csv", "tsv"):
        try:
            parsed = json.loads(data)
        except (ValueError, RecursionError):
            pass
        else:
            return "ipynb" if isinstance(parsed, dict) and isinstance(parsed.get("cells"), list) and "nbformat" in parsed else "json"
    if hint in _TEXT_FORMATS and hint not in ("json", "ipynb", "text"):
        return hint
    if head.lstrip().startswith("<?xml"):
        return "xml"
    if len(set(map(str.lower, _MAIL_HEADER.findall(re.split(r"\r?\n\r?\n", head, maxsplit=1)[0])))) >= 3:
        return "eml"
    return "text"


def is_served_document(content_type: str, url: str, body: bytes) -> bool:
    """Whether a web response is a file to convert rather than a page to clean."""
    mime = content_type.split(";")[0].strip().lower()
    if not body:
        return mime == "application/pdf"
    if "html" in mime:
        return body.startswith(b"%PDF-")
    found = sniff_binary(body)
    if found is not None:
        return bool(found)
    if mime not in _SERVED_AS_TEXT and not mime.endswith("+json"):
        return False
    return not _HTML_START.match(body[:65536].decode("utf-8", "replace")) and _hinted(url_filename(url), "") != "html"


def url_filename(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1])[:255]
