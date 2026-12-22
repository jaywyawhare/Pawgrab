import structlog
from fastapi import APIRouter

from pawgrab.ai.agent import run_agent
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.agent import AgentRequest, AgentResponse
from pawgrab.models.common import ErrorResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Agent"])


@router.post(
    "/agent",
    response_model=AgentResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
        502: {"model": ErrorResponse, "description": "Agent run failed"},
        503: {"model": ErrorResponse, "description": "LLM provider unavailable"},
    },
)
async def agent(req: AgentRequest):
    """Run a research agent that searches, fetches pages and follows links until it can answer the prompt.

    Seed urls and a JSON schema for the result are optional; effort sets the step budget.
    """
    metrics.agent_total.inc()
    try:
        return await run_agent(
            prompt=req.prompt,
            urls=[str(u) for u in req.urls],
            json_schema=req.json_schema,
            effort=req.effort,
            max_steps=req.max_steps,
            allowed_domains=req.allowed_domains,
            timeout=req.timeout,
            browser_pool=await try_browser_pool(),
            proxy_pool=await try_proxy_pool(),
        )
    except RuntimeError as exc:
        logger.warning("agent_provider_unavailable", error=str(exc))
        raise PawgrabError(
            status_code=503,
            code=ErrorCode.LLM_UNAVAILABLE,
            message="LLM provider unavailable: configure PAWGRAB_OPENAI_API_KEY (or another provider)",
        ) from exc
    except Exception as exc:
        logger.error("agent_failed", error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.AGENT_FAILED,
            message=f"Agent run failed: {type(exc).__name__}",
        ) from exc
