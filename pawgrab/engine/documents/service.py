from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from html import escape
from importlib.util import find_spec

import orjson
import structlog

from pawgrab.ai.vision import is_llm_configured, transcribe
from pawgrab.config import settings
from pawgrab.engine.cleaner import EXACT_TITLE, extract_content
from pawgrab.engine.converter import html_to_markdown
from pawgrab.engine.documents.base import Document, DocumentError, Limits, Section
from pawgrab.engine.documents.convert import convert_data, load
from pawgrab.engine.documents.detect import FORMATS, detect, url_filename
from pawgrab.engine.documents.pdf import _ranges, ocr_languages_missing, tessdata_folder
from pawgrab.engine.documents.textual import markdown_html
from pawgrab.models.document import DocumentInfo, DocumentOptions, DocumentPage, FormatInfo, OcrInfo, OcrMode, ParseFormatsResponse

logger = structlog.get_logger()
_IN_PROCESS = frozenset({"text", "json", "xml", "csv", "tsv", "html"})
_CHILD_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "SYSTEMROOT", "TMPDIR")
_GRACE_S = 10.0
_MIN_SECONDS = 5.0
_LLM_PARALLEL = 3
_UNSUPPORTED = {
    "": "This file type is not supported. GET /parse/formats lists the ones that are",
    "doc": "Legacy Word files (.doc) are not supported: save the file as .docx",
    "ppt": "Legacy PowerPoint files (.ppt) are not supported: save the file as .pptx",
}
_NO_ENGINE = "no OCR engine is available: install Tesseract with its language data, or configure an LLM provider whose model accepts images"
_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.I)
_slots = asyncio.Semaphore(settings.document_concurrency)


@dataclass(slots=True)
class ReadDocument:
    info: DocumentInfo
    html: str = ""
    warnings: list[str] = field(default_factory=list)
    verbatim: dict[str, str] = field(default_factory=dict)
    error: DocumentError | None = None
    incomplete: bool = False


@lru_cache(maxsize=1)
def _local_ocr() -> str | None:
    """Folder of the local OCR engine's language data, if every configured language is there."""
    folder = tessdata_folder()
    return folder if folder and not ocr_languages_missing(folder, settings.document_ocr_languages) else None


def _ocr_engine(mode: OcrMode) -> str | None:
    if mode == OcrMode.OFF:
        return None
    if _local_ocr():
        return "local"
    return "llm" if mode != OcrMode.LOCAL and is_llm_configured() else None


def _child_env() -> dict[str, str]:
    """Environment of the converter process: no API keys, and the module path of this one."""
    path = os.pathsep.join(entry or os.getcwd() for entry in sys.path)
    return {**{name: os.environ[name] for name in _CHILD_ENV if name in os.environ}, "PYTHONPATH": path, "PYTHONSAFEPATH": "1", "PYTHONIOENCODING": "utf-8"}


async def _convert_isolated(data: bytes, fmt: str, limits: Limits) -> Document:
    """Convert a file in a process of its own, so a hostile one can neither hang nor crash the server."""
    try:
        async with asyncio.timeout(limits.seconds / 2):
            await _slots.acquire()
    except TimeoutError:
        raise DocumentError("timeout", "Too many documents are being converted: try again later") from None
    try:
        limits = replace(limits, seconds=max(limits.seconds - (time.monotonic() - limits.started), _MIN_SECONDS))
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pawgrab.engine.documents.convert",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_child_env(),
        )
        request = {"format": fmt, "limits": {key: value for key, value in asdict(limits).items() if key != "started"}}
        try:
            async with asyncio.timeout(limits.seconds + _GRACE_S):
                raw, _ = await process.communicate(orjson.dumps(request) + b"\n" + data)
        except TimeoutError:
            raise DocumentError("timeout", f"The document took longer than {limits.seconds + _GRACE_S:.0f}s to convert") from None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    finally:
        _slots.release()
    if process.returncode or not raw:
        logger.warning("document_converter_died", format=fmt, exit_code=process.returncode)
        raise DocumentError("unreadable", "The document could not be converted: it crashed the converter or needed too much memory")
    return await asyncio.to_thread(_loaded, raw)


def _loaded(raw: bytes) -> Document:
    if raw.startswith(b'{"error"'):
        reply = orjson.loads(raw)
        raise DocumentError(reply["error"], reply["message"])
    return load(raw)


async def _transcribe_scans(document: Document, seconds: float) -> None:
    """Fill in the pages the converter left for the vision LLM, marking the document incomplete when some fail."""
    gate = asyncio.Semaphore(_LLM_PARALLEL)
    sections = {section.number: section for section in document.sections}
    failures: dict[int, str] = {}

    async def read(number: int, picture: bytes) -> None:
        async with gate:
            try:
                text = await transcribe(picture)
            except Exception as exc:
                logger.warning("document_ocr_failed", page=number, error=type(exc).__name__)
                failures[number] = type(exc).__name__
                return
        section = sections.setdefault(number, Section(number, ""))
        if not text:
            return
        section.html = await asyncio.to_thread(markdown_html, text, raw_html=False)
        section.ocr = True

    tasks = {asyncio.ensure_future(read(number, picture)): number for number, picture in document.scans}
    try:
        _, late = await asyncio.wait(tasks, timeout=seconds)
        failures |= {tasks[task]: "timeout" for task in late}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    document.sections = [sections[number] for number in sorted(sections)]
    if failures:
        document.incomplete = True
        reasons = ", ".join(sorted(set(failures.values())))
        document.warnings.append(f"The vision LLM could not read pages {_ranges(sorted(failures))} ({reasons}). The configured model must accept images")


def _scan_warning(pages: list[int], mode: OcrMode) -> str:
    """Why scanned pages have no text, and what would give them some."""
    lead = f"Pages {_ranges(pages)} are pictures without text"
    if mode == OcrMode.OFF:
        return f"{lead} and OCR is off"
    if mode == OcrMode.LOCAL and is_llm_configured():
        return f"{lead} and this server has no local OCR engine: set ocr to 'auto' to read them with the configured LLM"
    return f"{lead} and {_NO_ENGINE}"


def _page(document: Document, info: DocumentInfo) -> str:
    """The whole document as one HTML page carrying its metadata."""
    title = escape(info.title or info.filename or "Document")
    names = {"author": info.author, "description": info.subject, "date": info.created}
    head = "".join(f'<meta name="{name}" content="{escape(value)}">' for name, value in names.items() if value)
    body = "\n".join(section.html for section in document.sections if section.html)
    language = f' lang="{escape(info.language)}"' if info.language else ""
    return f'<html{language}><head><title>{title}</title><meta name="{EXACT_TITLE}" content="{title}">{head}</head><body>\n{body}\n</body></html>'


def _clean_page(html: str) -> tuple[str, str]:
    cleaned = extract_content(html)
    return cleaned.content_html, cleaned.title or ""


async def convert_document(
    data: bytes, options: DocumentOptions, *, filename: str = "", content_type: str = "", seconds: float | None = None, only_main_content: bool = False
) -> ReadDocument:
    """Convert a file to HTML. A file that cannot be read gives a result with its error set.
    @param seconds float - time for the conversion, OCR included
    @param only_main_content bool - clean an HTML file like a scraped page
    """
    result = ReadDocument(DocumentInfo(filename=filename or None, size_bytes=len(data)))
    try:
        await _convert(result, data, options, content_type, settings.document_timeout if seconds is None else min(seconds, settings.document_timeout), only_main_content)
    except DocumentError as exc:
        logger.info("document_not_converted", format=result.info.format, reason=exc.kind)
        result.error = exc
    return result


async def _convert(result: ReadDocument, data: bytes, options: DocumentOptions, content_type: str, seconds: float, only_main_content: bool) -> None:
    info = result.info
    if len(data) > settings.document_max_bytes:
        raise DocumentError("too_large", f"The document has {len(data)} bytes, more than the {settings.document_max_bytes} allowed")
    if not data:
        raise DocumentError("unreadable", "The file is empty")
    fmt = await asyncio.to_thread(detect, data, info.filename or "", content_type)
    if fmt == "encrypted":
        raise DocumentError("encrypted", "The document is password protected")
    info.format = fmt or None
    if fmt not in FORMATS:
        raise DocumentError("unsupported", _UNSUPPORTED.get(fmt, _UNSUPPORTED[""]))
    engine = await asyncio.to_thread(_ocr_engine, options.ocr) if fmt in ("pdf", "image") else None
    limits = Limits(
        seconds=max(seconds, _MIN_SECONDS),
        pages=options.pages,
        max_pages=settings.document_max_pages,
        ocr=options.ocr.value,
        ocr_engine=engine,
        ocr_max_pages=settings.document_ocr_max_pages,
        ocr_languages=settings.document_ocr_languages,
        tessdata=_local_ocr() if engine == "local" else None,
        charset=charset[1] if (charset := _CHARSET.search(content_type)) else "",
    )
    if fmt in _IN_PROCESS:
        document = await asyncio.to_thread(convert_data, data, fmt, limits)
    else:
        document = await _convert_isolated(data, fmt, limits)
    result.warnings = document.warnings
    failed_scans = False
    if document.scans:
        await _transcribe_scans(document, max(limits.seconds - (time.monotonic() - limits.started), _MIN_SECONDS))
        failed_scans = document.incomplete
    result.incomplete = document.incomplete
    if document.unread_scans:
        result.warnings.append(_scan_warning(document.unread_scans, options.ocr))
    elif options.ocr == OcrMode.FORCE and fmt in ("pdf", "image") and engine is None:
        result.warnings.append(f"OCR was not used: {_NO_ENGINE}")
    for key, value in document.info.items():
        setattr(info, key, value)
    if info.has_macros:
        result.warnings.append("The file carries macros. They were not run")
    if options.pages and not info.page_unit:
        result.warnings.append(f"'pages' does not apply to {fmt} files: the whole file was read")
    info.ocr_pages = [section.number for section in document.sections if section.ocr]
    info.ocr_engine = engine if info.ocr_pages else None
    if info.page_unit:
        info.pages_read = len(document.sections)
    if fmt == "html":
        if only_main_content and document.sections:
            document.sections[0].html, info.title = await asyncio.to_thread(_clean_page, document.sections[0].html)
        result.html = document.sections[0].html
    else:
        result.html = await asyncio.to_thread(_page, document, info)
    result.verbatim = document.verbatim
    if options.include_pages:
        info.pages = await asyncio.to_thread(_split_pages, document)
    if not any(section.html.strip() for section in document.sections):
        if document.unread_scans or failed_scans:
            raise DocumentError("no_text", result.warnings[-1])
        result.warnings.append("The document holds no text")


def _split_pages(document: Document) -> list[DocumentPage]:
    return [DocumentPage(number=s.number, title=s.title or None, ocr=s.ocr, markdown=html_to_markdown(s.html)) for s in document.sections]


async def read_response(result, options: DocumentOptions | None = None, *, seconds: float | None = None) -> ReadDocument:
    """Convert the file a fetch returned and put its HTML in ``result.html``."""
    document = await convert_document(
        result.content_bytes, options or DocumentOptions(), filename=url_filename(result.url), content_type=result.header("content-type") or "", seconds=seconds
    )
    result.html = document.html
    return document


async def fill_html(result) -> None:
    """Convert a fetched file for a caller that needs HTML. Raises DocumentError when it cannot be read."""
    if result.content_bytes is not None:
        document = await read_response(result)
        if document.error:
            raise document.error


def supported_formats() -> ParseFormatsResponse:
    """What this server can convert, with the reason for whatever it cannot."""
    formats = []
    local, llm = bool(_local_ocr()), is_llm_configured()
    for name, spec in FORMATS.items():
        reason = None
        kinds = (spec.extensions, spec.mimes)
        if name == "image" and find_spec("PIL") is None:
            kinds = tuple([kind for kind in names if not kind.endswith(("webp", "avif"))] for names in kinds)
        if spec.module and find_spec(spec.module) is None:
            reason = f"Needs the package '{spec.package}': pip install 'pawgrab[documents]'"
        elif name == "image" and not local and not llm:
            reason = "Needs an OCR engine: install Tesseract with its language data, or configure an LLM provider whose model accepts images"
        formats.append(FormatInfo(format=name, extensions=list(kinds[0]), mime_types=list(kinds[1]), available=reason is None, reason=reason))
    return ParseFormatsResponse(
        formats=formats,
        ocr=OcrInfo(local=local, llm=llm, languages=settings.document_ocr_languages.split("+"), max_pages=settings.document_ocr_max_pages),
        max_upload_bytes=min(settings.document_max_bytes, settings.max_request_body_bytes),
        max_pages=settings.document_max_pages,
    )
