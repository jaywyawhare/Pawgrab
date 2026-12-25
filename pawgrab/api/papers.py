from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Query

from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.papers import find_paper, paper_ref, related_papers, search_in_paper
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.papers import PaperResponse, RelatedPapersResponse
from pawgrab.utils.url_safety import assert_allowed_target

logger = structlog.get_logger()
router = APIRouter(tags=["Search"])

PaperId = Annotated[
    str, Query(min_length=3, max_length=500, description="arxiv:1706.03762, doi:10.1038/x, pmid:34265844, pmcid:PMC8371605, openalex:W3177828909, or a link to the paper")
]
PaperQuery = Annotated[str | None, Query(min_length=1, max_length=500)]
_RESPONSES = {
    404: {"model": ErrorResponse, "description": "Paper not found"},
    422: {"model": ErrorResponse, "description": "Validation error"},
    502: {"model": ErrorResponse, "description": "Paper index unavailable"},
}


def _unavailable(exc: Exception) -> PawgrabError:
    logger.warning("paper_index_failed", error=type(exc).__name__)
    return PawgrabError(502, ErrorCode.SEARCH_FAILED, "Paper index unavailable", str(exc) if type(exc) is RuntimeError else None)


async def _find(paper_id: str) -> tuple[dict, dict]:
    ref = paper_ref(paper_id)
    if ref is None:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, "Unrecognized paper id: use arxiv:, doi:, pmid:, pmcid: or openalex:")
    try:
        paper, work = await find_paper(ref)
    except Exception as exc:
        raise _unavailable(exc) from exc
    if paper is None:
        raise PawgrabError.not_found(paper_id, "Paper")
    if paper["link"]:
        assert_allowed_target(paper["link"])
    return paper, work


@router.get("/papers", response_model=PaperResponse, responses=_RESPONSES)
async def read_paper(id: PaperId, query: PaperQuery = None, limit: Annotated[int, Query(ge=1, le=20)] = 5):
    """Look up a research paper by id. With a query, search inside its open full text and return the best passages."""
    paper, _ = await _find(id)
    if not query:
        return PaperResponse(paper=paper, full_text_url=paper.get("full_text_url"))
    return PaperResponse(paper=paper, query=query, **await search_in_paper(paper, query, limit, await try_browser_pool(), await try_proxy_pool()))


@router.get("/papers/related", response_model=RelatedPapersResponse, responses=_RESPONSES)
async def related(
    id: PaperId,
    mode: Annotated[Literal["similar", "citations", "references"], Query(description="similar subject, papers citing it, or papers it cites")] = "similar",
    query: PaperQuery = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
):
    """Find papers related to one paper. A query ranks them by what you are looking for."""
    paper, work = await _find(id)
    try:
        results = await related_papers(paper, work, mode, query, limit)
    except Exception as exc:
        raise _unavailable(exc) from exc
    return RelatedPapersResponse(paper_id=paper["paper_id"], mode=mode, results=results, total=len(results))
