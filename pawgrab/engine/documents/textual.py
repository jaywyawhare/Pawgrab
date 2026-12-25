from __future__ import annotations

import email
import json
import posixpath
import re
from email import policy
from html import escape
from urllib.parse import unquote

from pawgrab.engine.documents.base import (
    Document,
    DocumentError,
    Limits,
    Section,
    clean_text,
    code_block,
    decode_text,
    escape_lines,
    fragment,
    one_line,
    open_zip,
    paragraphs,
    parse_xml,
    read_metadata,
    read_part,
)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FRONT_MATTER = re.compile(r"---\n(.*?)\n(?:---|\.\.\.)\n", re.S)
_FRONT_MATTER_FIELD = re.compile(r"^(title|author|description|date|lang)\s*:\s*[\"']?(.+?)[\"']?\s*$", re.M | re.I)
_XML_ENCODING = re.compile(rb"\s*<\?xml[^>]*\bencoding=[\"']([\w.-]+)")
_MAX_OUTPUTS = 200


def markdown_html(text: str, *, raw_html: bool = True) -> str:
    """Render Markdown with tables and strikethrough."""
    from markdown_it import MarkdownIt

    rendered = MarkdownIt("commonmark", {"html": raw_html}).enable(["table", "strikethrough"]).render(text)
    return fragment(rendered) if raw_html else rendered


def convert_text(data: bytes, limits: Limits) -> Document:
    document = Document()
    text = clean_text(decode_text(data, document.warnings, limits.charset))
    document.verbatim = {"markdown": text.strip(), "text": text.strip()}
    document.sections.append(Section(1, paragraphs(text)))
    return document


def convert_markdown(data: bytes, limits: Limits) -> Document:
    document = Document()
    text = clean_text(decode_text(data, document.warnings, limits.charset)).replace("\r\n", "\n")
    document.verbatim = {"markdown": text.strip()}
    if match := _FRONT_MATTER.match(text):
        names = {"description": "subject", "date": "created", "lang": "language"}
        document.info = {names.get(key.lower(), key.lower()): value for key, value in _FRONT_MATTER_FIELD.findall(match[1])}
        text = text[match.end() :]
    if not document.info.get("title") and (heading := re.search(r"^#\s+(.+?)\s*#*$", text, re.M)):
        document.info["title"] = heading[1]
    document.sections.append(Section(1, markdown_html(text)))
    return document


def convert_code(data: bytes, limits: Limits, *, language: str) -> Document:
    """Keep structured text such as JSON as one code block."""
    document = Document()
    declared = _XML_ENCODING.match(data)
    text = clean_text(decode_text(data, document.warnings, declared[1].decode("ascii") if declared else limits.charset))
    document.verbatim = {"text": text.strip()}
    document.sections.append(Section(1, code_block(text, language) if text.strip() else ""))
    return document


def convert_html(data: bytes, limits: Limits) -> Document:
    """Hand the decoded page over as it is; the caller cleans it like any scraped page."""
    document = Document()
    declared = re.search(rb'charset=["\']?\s*([\w-]+)', data[:4096], re.I)
    document.sections.append(Section(1, decode_text(data, document.warnings, declared[1].decode("ascii") if declared else limits.charset)))
    return document


def _joined(value) -> str:
    return "".join(map(str, value)) if isinstance(value, list) else str(value or "")


def _cell_output(output: dict) -> str:
    """Text of one notebook output."""
    if output.get("output_type") == "stream":
        return _joined(output.get("text"))
    if output.get("output_type") == "error":
        return _ANSI.sub("", "\n".join(map(str, output.get("traceback") or [output.get("evalue", "")])))
    data = output.get("data")
    return _joined(data.get("text/plain")) if isinstance(data, dict) else ""


def convert_notebook(data: bytes, limits: Limits) -> Document:
    """Convert a Jupyter notebook: prose, code and text outputs."""
    document = Document()
    notebook = json.loads(decode_text(data, document.warnings))
    metadata = notebook.get("metadata") if isinstance(notebook.get("metadata"), dict) else {}
    spec = metadata.get("language_info") or metadata.get("kernelspec") or {}
    language = str(spec.get("name") or "python") if isinstance(spec, dict) else "python"
    if title := metadata.get("title"):
        document.info["title"] = clean_text(str(title))
    parts: list[str] = []
    pictures = 0
    for cell in notebook["cells"]:
        if limits.expired():
            document.warnings.append("The notebook is too slow to read: the end is missing")
            break
        if not isinstance(cell, dict):
            continue
        source = clean_text(_joined(cell.get("source")))
        if cell.get("cell_type") == "markdown":
            parts.append(markdown_html(source))
        elif source.strip():
            parts.append(code_block(source, language if cell.get("cell_type") == "code" else ""))
        for output in (cell.get("outputs") or [])[:_MAX_OUTPUTS]:
            if not isinstance(output, dict):
                continue
            if text := _cell_output(output).strip("\n"):
                parts.append(code_block(text))
            pictures += any(str(kind).startswith("image/") for kind in output.get("data") or ())
    if pictures:
        document.warnings.append(f"{pictures} picture output(s) were left out")
    document.sections.append(Section(1, "\n".join(parts)))
    return document


def convert_email(data: bytes, limits: Limits) -> Document:
    """Convert an e-mail: headers, body and the names of its attachments."""
    message = email.message_from_bytes(data, policy=policy.default)

    def header(name: str) -> str:
        try:
            return one_line(str(message.get(name) or ""))
        except Exception:
            return ""

    document = Document(info={"title": header("Subject"), "author": header("From"), "created": header("Date")})
    parts = [f"<h1>{escape(header('Subject'), quote=False)}</h1>"] if header("Subject") else []
    fields = [f"<strong>{name}:</strong> {escape(value, quote=False)}" for name in ("From", "To", "Cc", "Date") if (value := header(name))]
    parts.append(f"<p>{'<br>'.join(fields)}</p>" if fields else "")
    body = _mail_body(message)
    if body is not None:
        content = decode_part(body)
        parts.append(fragment(content) if body.get_content_type() == "text/html" else paragraphs(content))
    attached = [part for part in message.iter_attachments()] if message.is_multipart() else []
    if attached:
        parts.append("<h2>Attachments</h2><ul>")
        for part in attached[:500]:
            name = clean_text(part.get_filename() or "unnamed")
            size = len(part.get_payload(decode=True) or b"")
            parts.append(f"<li>{escape_lines(name)} ({escape(part.get_content_type())}, {size} bytes)</li>")
        parts.append("</ul>")
        document.warnings.append(f"{len(attached)} attachment(s) are listed but not read")
    document.sections.append(Section(1, "\n".join(filter(None, parts))))
    return document


def decode_part(part) -> str:
    """Text of a mail part, whatever charset it claims."""
    try:
        return str(part.get_content())
    except (LookupError, UnicodeError, ValueError):
        return decode_text(part.get_payload(decode=True) or b"")


def _mail_body(message):
    """The part to read as the body, also when a cut or broken mail lacks the parts it announces."""
    try:
        body = message.get_body(preferencelist=("html", "plain"))
    except AttributeError:
        body = None
    return body or next((p for p in message.walk() if not p.is_multipart() and p.get_content_maintype() in ("text", "multipart") and not p.is_attachment()), None)


def convert_epub(data: bytes, limits: Limits) -> Document:
    """Convert an e-book, one section per chapter in reading order."""
    with open_zip(data) as archive:
        container = read_part(archive, "META-INF/container.xml")
        rootfile = next(parse_xml(container).iter("{*}rootfile"), None) if container else None
        package = read_part(archive, rootfile.get("full-path", "")) if rootfile is not None else None
        if not package:
            raise DocumentError("unreadable", "The e-book is damaged: it has no package file")
        folder = posixpath.dirname(rootfile.get("full-path"))
        root = parse_xml(package)
        manifest = {item.get("id"): item for item in root.iter("{*}item")}
        chapters = [manifest[ref.get("idref")] for ref in root.iter("{*}itemref") if ref.get("idref") in manifest and ref.get("linear") != "no"]
        paths = [posixpath.normpath(posixpath.join(folder, unquote(item.get("href", "").partition("#")[0]))) for item in chapters]
        encryption = read_part(archive, "META-INF/encryption.xml")
        if encryption:
            locked = {unquote(ref.get("URI", "")) for ref in parse_xml(encryption).iter("{*}CipherReference")}
            if locked.intersection(paths):
                raise DocumentError("encrypted", "The e-book is protected by DRM")
        names = {"title": "title", "author": "creator", "subject": "subject", "language": "language", "created": "date"}
        document = Document(info=read_metadata(root, names))
        document.info.update(page_unit="chapter", page_count=len(chapters))
        missing = 0
        for number in limits.select(len(chapters), "chapter", document.warnings):
            if limits.expired():
                document.warnings.append(f"The e-book is too slow to read: stopped before chapter {number}")
                break
            chapter = read_part(archive, paths[number - 1])
            if chapter is None:
                missing += 1
                continue
            declared = _XML_ENCODING.match(chapter)
            body = fragment(decode_text(chapter, document.warnings, declared[1].decode("ascii") if declared else ""))
            heading = re.search(r"<h[1-3]\b[^>]*>(.*?)</h[1-3]>", body, re.S)
            title = " ".join(re.sub(r"<[^>]+>", " ", heading[1]).split()) if heading else ""
            document.sections.append(Section(number, body, title))
    if missing:
        document.warnings.append(f"{missing} chapter(s) are missing from the file")
    return document
