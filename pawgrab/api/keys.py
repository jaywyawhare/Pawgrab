import dataclasses
import time

from fastapi import APIRouter, Request

from pawgrab.config import settings
from pawgrab.engine import api_keys, live_session
from pawgrab.engine.access import ApiKey
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.middleware.access import grantable_scopes
from pawgrab.models.access import CreateKeyRequest, CreateKeyResponse, KeyInfo, KeyListResponse
from pawgrab.models.common import ErrorResponse

router = APIRouter(tags=["Keys"], responses={403: {"model": ErrorResponse, "description": "Needs the admin key"}})


def _info(key: ApiKey) -> dict:
    return {**dataclasses.asdict(key), "expired": key.expired}


def _require_admin_key() -> None:
    """Refuse to hand out keys on a server that does not check them."""
    if not settings.api_key:
        raise PawgrabError(409, ErrorCode.VALIDATION_ERROR, "Set PAWGRAB_API_KEY first: without it the server accepts every request")


@router.post("/keys", response_model=CreateKeyResponse, status_code=201, responses={409: {"model": ErrorResponse, "description": "The server has no admin key"}})
async def create_key(req: CreateKeyRequest, request: Request):
    """Create an API key with its own scopes, domains and limits. The key itself is returned only once."""
    _require_admin_key()
    scopes = sorted({scope.strip().lower() for scope in req.scopes})
    if unknown := set(scopes) - grantable_scopes(request.app):
        raise PawgrabError(422, ErrorCode.VALIDATION_ERROR, f"Unknown scopes: {', '.join(sorted(unknown))}", f"Available: {', '.join(sorted(grantable_scopes(request.app)))}")
    try:
        key, token = await api_keys.create(
            name=req.name,
            scopes=scopes,
            allowed_domains=req.allowed_domains,
            blocked_domains=req.blocked_domains,
            rate_limit_rpm=req.rate_limit_rpm,
            max_concurrency=req.max_concurrency,
            expires_at=int(time.time() + req.expires_in_days * 86400) if req.expires_in_days else None,
        )
    except ValueError as exc:
        raise PawgrabError(409, ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    return CreateKeyResponse(**_info(key), key=token, webhook_secret=api_keys.webhook_secret(key.id) or None)


@router.get("/keys", response_model=KeyListResponse)
async def list_keys(request: Request):
    """List the managed keys, newest first, without the keys themselves."""
    keys = [KeyInfo(**_info(key)) for key in await api_keys.list_all()]
    return KeyListResponse(keys=keys, total=len(keys), available_scopes=sorted(grantable_scopes(request.app)))


@router.delete("/keys/{key_id}", responses={404: {"model": ErrorResponse, "description": "Key not found"}})
async def revoke_key(key_id: str):
    """Revoke a key at once, cancel the jobs it has running and close its live sessions. Its queued jobs and schedules no longer start."""
    if not await api_keys.revoke(key_id):
        raise PawgrabError.not_found(key_id, "API key")
    await live_session.end_all_of(key_id)
    return {"success": True, "id": key_id}
