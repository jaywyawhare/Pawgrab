import structlog
from fastapi import APIRouter, Request, Response

from pawgrab.api.disconnect import while_connected
from pawgrab.dependencies import try_browser_pool
from pawgrab.engine import live_session
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.interact import (
    InteractMode,
    InteractRequest,
    InteractResponse,
    StartLiveRequest,
    StartLiveResponse,
)
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
router = APIRouter(tags=["Interact"])


def _live_url(scrape_id: str) -> str:
    return f"/scrape/{scrape_id}/live.png"


def expired(scrape_id: str) -> PawgrabError:
    return PawgrabError(status_code=404, code=ErrorCode.SESSION_EXPIRED, message=f"Live session not found or expired: {scrape_id}")


def _page_failed(exc: Exception) -> PawgrabError:
    return PawgrabError(status_code=502, code=ErrorCode.FETCH_FAILED, message=f"The live page failed: {type(exc).__name__}")


async def guard(url: str | None) -> None:
    """Refuse to open a private address, or a page that robots.txt blocks."""
    if url is None:
        return
    try:
        await guard_url(url)
    except SSRFError:
        raise PawgrabError.private_url() from None
    except PermissionError:
        raise PawgrabError.robots_blocked() from None


@router.post(
    "/scrape/live",
    response_model=StartLiveResponse,
    responses={
        400: {"model": ErrorResponse, "description": "URL targets a private address"},
        403: {"model": ErrorResponse, "description": "Blocked by robots.txt"},
        503: {"model": ErrorResponse, "description": "Browser pool unavailable or at capacity"},
    },
)
async def start_live(request: Request, req: StartLiveRequest):
    """Open a URL in a live browser page and keep it alive for interaction."""
    url = str(req.url)
    await guard(url)
    pool = await try_browser_pool()
    if pool is None:
        raise PawgrabError(status_code=503, code=ErrorCode.BROWSER_UNAVAILABLE, message="Live sessions require a running browser pool")
    try:
        scrape_id, rendered = await while_connected(request, live_session.start(pool, url, req.timeout, [f.value for f in req.formats]))
    except PawgrabError:
        raise
    except SSRFError:
        raise PawgrabError.private_url() from None
    except RuntimeError as exc:
        raise PawgrabError(status_code=503, code=ErrorCode.BROWSER_UNAVAILABLE, message=str(exc)) from exc
    except Exception as exc:
        logger.error("live_start_failed", url=url, error=str(exc))
        raise PawgrabError.fetch_failed(exc) from exc
    return StartLiveResponse(scrape_id=scrape_id, url=url, live_view_url=_live_url(scrape_id), **rendered)


async def drive(request: Request, scrape_id: str, req: InteractRequest, url: str | None = None) -> dict:
    """Run a request's actions or prompt on a live page, mapping failures to API errors.
    @param url str - page to open first
    """
    formats = [f.value for f in req.formats]
    if req.mode == InteractMode.AI and not req.prompt:
        raise PawgrabError(status_code=422, code=ErrorCode.VALIDATION_ERROR, message="mode=ai requires a 'prompt'")
    if req.mode == InteractMode.AI:
        work = live_session.interact_ai(scrape_id, req.prompt, req.timeout, formats, url)
    else:
        work = live_session.interact_code(scrape_id, req.actions, req.timeout, formats, url)
    try:
        return await while_connected(request, work)
    except PawgrabError:
        raise
    except KeyError:
        raise expired(scrape_id) from None
    except SSRFError:
        raise PawgrabError.private_url() from None
    except Exception as exc:
        logger.error("live_interact_failed", scrape_id=scrape_id, error=str(exc))
        if req.mode == InteractMode.AI and isinstance(exc, RuntimeError):
            raise PawgrabError(status_code=503, code=ErrorCode.LLM_UNAVAILABLE, message="mode=ai requires a configured LLM provider") from exc
        raise _page_failed(exc) from exc


@router.post(
    "/scrape/{scrape_id}/interact",
    response_model=InteractResponse,
    responses={404: {"model": ErrorResponse, "description": "Session not found or expired"}},
)
async def interact(request: Request, scrape_id: str, req: InteractRequest):
    """Drive a live page with code actions or an AI prompt, then return refreshed content."""
    rendered = await drive(request, scrape_id, req)
    return InteractResponse(scrape_id=scrape_id, live_view_url=_live_url(scrape_id), **rendered)


@router.get(
    "/scrape/{scrape_id}/live.png",
    responses={404: {"model": ErrorResponse, "description": "Session not found or expired"}},
)
async def live_view(scrape_id: str):
    """Return a PNG screenshot of the current live page state."""
    try:
        png = await live_session.screenshot(scrape_id)
    except KeyError:
        raise expired(scrape_id) from None
    except SSRFError:
        raise PawgrabError.private_url() from None
    except Exception as exc:
        logger.error("live_view_failed", scrape_id=scrape_id, error=str(exc))
        raise _page_failed(exc) from exc
    return Response(content=png, media_type="image/png")


@router.delete(
    "/scrape/{scrape_id}",
    responses={404: {"model": ErrorResponse, "description": "Session not found"}},
)
async def close_live(scrape_id: str):
    """Close a live session and free its browser page."""
    if not await live_session.close(scrape_id):
        raise PawgrabError(status_code=404, code=ErrorCode.SESSION_EXPIRED, message=f"Live session not found: {scrape_id}")
    return {"success": True, "scrape_id": scrape_id}
