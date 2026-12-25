import asyncio

import structlog
from fastapi import APIRouter, Request

from pawgrab.ai.agent import run_agent
from pawgrab.ai.output import NOT_CONFIGURED
from pawgrab.ai.schema_check import schema_problem
from pawgrab.api.disconnect import while_connected
from pawgrab.dependencies import try_browser_pool, try_proxy_pool
from pawgrab.engine.metrics import metrics
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.agent import AgentRequest, AgentResponse
from pawgrab.models.common import ErrorResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Agent"])


async def check_schema(schema: dict | None) -> None:
    """Refuse a schema that no answer could be checked against, before any page or token is spent on it."""
    problem = await asyncio.to_thread(schema_problem, schema) if schema else None
    if problem:
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, "Validation error", f"schema: not a valid JSON Schema: {problem}")


@router.post(
    "/agent",
    response_model=AgentResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
        502: {"model": ErrorResponse, "description": "Agent run failed"},
        503: {"model": ErrorResponse, "description": "LLM provider unavailable"},
    },
)
async def agent(request: Request, req: AgentRequest):
    """Run a research agent that searches, fetches pages and follows links until it can answer the prompt.

    Seed urls and a JSON schema for the result are optional; effort sets the step budget.
    """
    await check_schema(req.json_schema)
    metrics.agent_total.inc()
    try:
        run = run_agent(**req.run_arguments(), browser_pool=await try_browser_pool(), proxy_pool=await try_proxy_pool())
        return await while_connected(request, run)
    except PawgrabError:
        raise
    except RuntimeError as exc:
        logger.warning("agent_provider_unavailable", error=str(exc))
        raise PawgrabError(503, ErrorCode.LLM_UNAVAILABLE, NOT_CONFIGURED) from exc
    except Exception as exc:
        logger.error("agent_failed", error=str(exc))
        raise PawgrabError(
            status_code=502,
            code=ErrorCode.AGENT_FAILED,
            message=f"Agent run failed: {type(exc).__name__}",
        ) from exc
