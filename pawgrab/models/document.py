from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

from .parse import ParseResponse

_PAGES_RE = re.compile(r"\d{1,6}(-(\d{1,6})?)?(,\d{1,6}(-(\d{1,6})?)?)*")


def _check_pages(value: str) -> str:
    value = "".join(value.split())
    if not _PAGES_RE.fullmatch(value):
        raise ValueError("use page numbers and ranges such as '1-5,8,12-'")
    for part in value.split(","):
        start, _, end = part.partition("-")
        if int(start) < 1 or (end and int(end) < int(start)):
            raise ValueError(f"'{part}' is not a valid range: pages start at 1 and ranges run upwards")
    return value


PageRange = Annotated[str, Field(max_length=200), AfterValidator(_check_pages)]


class OcrMode(StrEnum):
    OFF = "off"
    LOCAL = "local"
    AUTO = "auto"
    FORCE = "force"


class DocumentOptions(BaseModel):
    pages: PageRange | None = Field(default=None, description="Pages, slides or sheets to read, such as '1-5,8,12-'. Default: all")
    ocr: OcrMode = Field(
        default=OcrMode.LOCAL,
        description="Reading of scans and images: 'off', 'local' (this server's OCR engine), 'auto' (local engine, else the configured vision LLM), 'force' (auto, on every page)",
    )
    include_pages: bool = Field(default=False, description="Also return each page, slide, sheet or chapter as its own Markdown")


class DocumentPage(BaseModel):
    number: int = Field(description="Position in the document, starting at 1")
    title: str | None = Field(default=None, description="Sheet, slide or chapter title")
    ocr: bool = Field(default=False, description="Whether the text was read by OCR")
    markdown: str = ""


class DocumentInfo(BaseModel):
    format: str | None = Field(default=None, description="Detected format, e.g. 'pdf' or 'docx'")
    filename: str | None = None
    size_bytes: int = 0
    title: str | None = None
    author: str | None = None
    subject: str | None = None
    keywords: str | None = None
    language: str | None = None
    created: str | None = None
    modified: str | None = None
    page_unit: str | None = Field(default=None, description="What page numbers count: page, slide, sheet or chapter")
    page_count: int | None = Field(default=None, description="Pages, slides, sheets or chapters in the whole document")
    pages_read: int | None = Field(default=None, description="How many of them this response covers")
    ocr_pages: list[int] = Field(default_factory=list, description="Pages read by OCR")
    ocr_engine: str | None = Field(default=None, description="'local' or 'llm' when OCR was used")
    width: int | None = Field(default=None, description="Image width in pixels")
    height: int | None = Field(default=None, description="Image height in pixels")
    has_macros: bool = Field(default=False, description="Whether the file carries macros. They are never run")
    pages: list[DocumentPage] | None = Field(default=None, description="Each page on its own, when include_pages=true")


class FileParseResponse(ParseResponse):
    document: DocumentInfo


class FormatInfo(BaseModel):
    format: str
    extensions: list[str]
    mime_types: list[str]
    available: bool
    reason: str | None = Field(default=None, description="Why the format is unavailable on this server")


class OcrInfo(BaseModel):
    local: bool = Field(description="Whether this server has a local OCR engine with its language data")
    llm: bool = Field(description="Whether an LLM provider is configured; its model must accept images")
    languages: list[str]
    max_pages: int


class ParseFormatsResponse(BaseModel):
    formats: list[FormatInfo]
    ocr: OcrInfo
    max_upload_bytes: int
    max_pages: int
