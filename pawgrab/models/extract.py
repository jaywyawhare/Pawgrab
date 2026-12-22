from enum import StrEnum
from typing import Any

from pydantic import BaseModel


class ExtractionStrategy(StrEnum):
    LLM = "llm"
    CSS = "css"
    XPATH = "xpath"
    REGEX = "regex"


class ExtractResponse(BaseModel):
    success: bool
    url: str
    data: dict[str, Any] | list[dict[str, Any]] | None = None
    error: str | None = None
