from pathlib import PurePosixPath
from typing import Annotated

import orjson
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.concurrency import run_in_threadpool

from pawgrab.config import settings
from pawgrab.engine.converter import convert
from pawgrab.engine.documents.base import DocumentError
from pawgrab.engine.documents.service import ReadDocument, convert_document, supported_formats
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse, OutputFormat
from pawgrab.models.document import DocumentOptions, FileParseResponse, OcrMode, PageRange, ParseFormatsResponse

router = APIRouter(tags=["Parse"])
_ERRORS = {
    "unsupported": (415, ErrorCode.UNSUPPORTED_DOCUMENT),
    "missing": (501, ErrorCode.UNSUPPORTED_DOCUMENT),
    "too_large": (413, ErrorCode.VALIDATION_ERROR),
    "timeout": (504, ErrorCode.TIMEOUT),
}


def _output_formats(values: list[str]) -> list[OutputFormat]:
    """Formats from repeated form fields or a comma-separated one."""
    try:
        return list(dict.fromkeys(OutputFormat(name.strip().lower()) for value in values for name in value.split(",") if name.strip())) or [OutputFormat.MARKDOWN]
    except ValueError as exc:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, "Validation error", f"formats: {exc}; use any of {', '.join(OutputFormat)}") from None


def _error(exc: DocumentError) -> PawgrabError:
    status, code = _ERRORS.get(exc.kind, (422, ErrorCode.DOCUMENT_UNREADABLE))
    return PawgrabError(status, code, str(exc))


def _build(document: ReadDocument, formats: list[OutputFormat]) -> FileParseResponse:
    response = FileParseResponse(success=document.error is None, title=document.info.title, warnings=document.warnings, document=document.info)
    if document.error:
        response.error = str(document.error)
        return response
    for fmt in formats:
        converted = document.verbatim.get(fmt.value) or convert(document.html, fmt)
        setattr(response, fmt.field, orjson.loads(converted) if fmt == OutputFormat.JSON else converted)
    return response


@router.post(
    "/parse/file",
    response_model=FileParseResponse,
    responses={
        413: {"model": ErrorResponse, "description": "File too large, or it unpacks to too much"},
        415: {"model": ErrorResponse, "description": "File type not supported"},
        422: {"model": ErrorResponse, "description": "Validation error, or a damaged or password protected file"},
        501: {"model": ErrorResponse, "description": "This server lacks the package the format needs"},
        504: {"model": ErrorResponse, "description": "Conversion took too long"},
    },
)
async def parse_file(
    file: Annotated[UploadFile, File(description="The document to convert")],
    formats: Annotated[list[str], Form(description="Output formats, repeated or comma-separated: markdown, html, text, json, csv, xml")] = ["markdown"],  # noqa: B006
    pages: Annotated[PageRange | None, Form(description="Pages, slides or sheets to read, such as '1-5,8,12-'")] = None,
    ocr: Annotated[OcrMode, Form(description="Reading of scans: off, local, auto (local engine, else the configured LLM) or force (every page)")] = OcrMode.AUTO,
    include_pages: Annotated[bool, Form(description="Also return each page, slide, sheet or chapter as its own Markdown")] = False,
    only_main_content: Annotated[bool, Form(description="For HTML files, keep only the main content")] = True,
):
    """Convert an uploaded document (PDF, Office, OpenDocument, e-book, spreadsheet, e-mail, notebook, image or text) to clean output formats."""
    wanted = _output_formats(formats)
    data = await file.read(settings.document_max_bytes + 1)
    document = await convert_document(
        data,
        DocumentOptions(pages=pages, ocr=ocr, include_pages=include_pages),
        filename=PurePosixPath((file.filename or "").replace("\\", "/")).name[:255],
        content_type=file.content_type or "",
        only_main_content=only_main_content,
    )
    if document.error and document.error.kind != "no_text":
        raise _error(document.error)
    return await run_in_threadpool(_build, document, wanted)


@router.get("/parse/formats", response_model=ParseFormatsResponse)
def parse_formats():
    """List the document formats this server can convert, its OCR engines and its limits."""
    return supported_formats()
