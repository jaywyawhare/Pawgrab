import structlog
from fastapi import APIRouter

from pawgrab.ai.answer import SearchUnavailableError, research_answer
from pawgrab.ai.output import NOT_CONFIGURED, LLMNotConfiguredError
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.answer import AnswerRequest, AnswerResponse
from pawgrab.models.common import ErrorResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Answer"])


@router.post(
    "/answer",
    response_model=AnswerResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
        502: {"model": ErrorResponse, "description": "Search or LLM provider error"},
        503: {"model": ErrorResponse, "description": "LLM provider unavailable"},
    },
)
async def answer(req: AnswerRequest):
    """Search the web, read the best pages and answer a question with numbered citations.

    Every citation carries a passage that was checked to be on the page. Give a schema to also get structured data with sources per field.
    """
    metrics.answer_total.inc()
    try:
        return await research_answer(req, browser_pool=await try_browser_pool(), proxy_pool=await try_proxy_pool())
    except LLMNotConfiguredError as exc:
        logger.warning("answer_provider_unavailable", error=str(exc))
        raise PawgrabError(503, ErrorCode.LLM_UNAVAILABLE, NOT_CONFIGURED) from exc
    except SearchUnavailableError as exc:
        logger.error("answer_search_failed", error=str(exc))
        raise PawgrabError(502, ErrorCode.SEARCH_FAILED, "Search provider error") from exc
    except Exception as exc:
        logger.error("answer_failed", error=str(exc))
        raise PawgrabError(502, ErrorCode.AGENT_FAILED, f"Answer failed: {type(exc).__name__}") from exc
