import structlog
from fastapi import APIRouter, Request
from redis.exceptions import RedisError

from pawgrab.api.disconnect import while_connected
from pawgrab.api.interact import drive, expired, guard, live_view
from pawgrab.config import settings
from pawgrab.dependencies import try_browser_pool
from pawgrab.engine import live_session
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.browser_session import (
    BrowserSessionInfo,
    BrowserSessionList,
    BrowserSessionPage,
    CreateBrowserSessionRequest,
    SessionInteractRequest,
    SessionInteractResponse,
)
from pawgrab.models.common import ErrorResponse
from pawgrab.utils.url_safety import SSRFError

logger = structlog.get_logger()
router = APIRouter(prefix="/browser/sessions", tags=["Browser sessions"])

_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Session not found or expired"}}
_REFUSED = {
    400: {"model": ErrorResponse, "description": "URL targets a private address"},
    403: {"model": ErrorResponse, "description": "Blocked by robots.txt"},
}


def _page(session_id: str, rendered: dict) -> dict:
    """Response fields for a rendered page of an open session."""
    try:
        expires_at = live_session.describe(session_id)["expires_at"]
    except KeyError:
        raise expired(session_id) from None
    return {"id": session_id, "expires_at": expires_at, "screenshot_url": f"/browser/sessions/{session_id}/screenshot", **rendered}


@router.post(
    "",
    response_model=BrowserSessionPage,
    responses={
        **_REFUSED,
        404: {"model": ErrorResponse, "description": "Profile not found"},
        409: {"model": ErrorResponse, "description": "Another session is saving to the profile"},
        503: {"model": ErrorResponse, "description": "Browser pool unavailable or too many open sessions"},
    },
)
async def create_session(request: Request, req: CreateBrowserSessionRequest):
    """Open a browser session to drive step by step, on a page or blank, optionally with a saved profile."""
    url = str(req.url) if req.url else None
    await guard(url)
    pool = await try_browser_pool()
    if pool is None:
        raise PawgrabError(503, ErrorCode.BROWSER_UNAVAILABLE, "Browser sessions require a running browser pool")
    work = live_session.start(pool, url, req.timeout, [f.value for f in req.formats], ttl=req.ttl, idle_ttl=req.idle_ttl, profile=req.profile, save_profile=req.save_profile)
    try:
        session_id, rendered = await while_connected(request, work)
    except (PawgrabError, RedisError):
        raise
    except SSRFError:
        raise PawgrabError.private_url() from None
    except live_session.CapacityError as exc:
        raise PawgrabError(503, ErrorCode.BROWSER_UNAVAILABLE, str(exc)) from exc
    except Exception as exc:
        logger.error("browser_session_start_failed", url=url, error=str(exc))
        raise PawgrabError.fetch_failed(exc) from exc
    return _page(session_id, rendered)


@router.get("", response_model=BrowserSessionList)
async def list_sessions():
    """List the open browser sessions of this server process, newest first."""
    sessions = live_session.listing()
    return BrowserSessionList(sessions=sessions, total=len(sessions), limit=settings.live_session_max)


@router.get("/{session_id}", response_model=BrowserSessionInfo, responses=_NOT_FOUND)
async def get_session(session_id: str):
    """Get an open session's current URL and expiry, without extending its idle time."""
    try:
        return live_session.describe(session_id)
    except KeyError:
        raise expired(session_id) from None


@router.post("/{session_id}/interact", response_model=SessionInteractResponse, responses={**_REFUSED, **_NOT_FOUND})
async def interact(request: Request, session_id: str, req: SessionInteractRequest):
    """Optionally open a URL, run typed actions or an AI prompt, and return the page as it is now."""
    if not live_session.exists(session_id):
        raise expired(session_id)
    url = str(req.url) if req.url else None
    await guard(url)
    return _page(session_id, await drive(request, session_id, req, url))


@router.get("/{session_id}/screenshot", responses=_NOT_FOUND)
async def screenshot(session_id: str):
    """Get a PNG screenshot of the session's page."""
    return await live_view(session_id)


@router.delete("/{session_id}", responses=_NOT_FOUND)
async def delete_session(session_id: str):
    """End a session, saving its profile first when it was opened with save_profile."""
    closed = await live_session.end(session_id)
    if closed is None:
        raise expired(session_id)
    return {"success": True, "id": session_id, "profile_saved": closed["profile_saved"]}
