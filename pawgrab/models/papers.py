from typing import Any

from pydantic import BaseModel, Field


class PaperPassage(BaseModel):
    text: str
    score: float


class PaperResponse(BaseModel):
    success: bool = True
    paper: dict[str, Any] = Field(description="Paper record: paper_id, title, link, authors, abstract, published_at, source, citation_count, ids, full_text_url")
    query: str | None = None
    full_text: bool | None = Field(default=None, description="With a query, whether passages come from the full text (true) or only the abstract (false)")
    full_text_url: str | None = Field(default=None, description="Address of an open copy of the paper")
    passages: list[PaperPassage] = Field(default_factory=list, description="Passages that match the query best, best first")


class RelatedPapersResponse(BaseModel):
    success: bool = True
    paper_id: str
    mode: str
    results: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
