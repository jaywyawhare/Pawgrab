from fastapi import APIRouter, Query

from pawgrab.api.jobs import paging
from pawgrab.engine import profiles
from pawgrab.exceptions import PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.profile import ProfileInfo, ProfileList, ProfileName, SaveProfileRequest

router = APIRouter(prefix="/browser/profiles", tags=["Browser profiles"])

_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Profile not found"}}
_BUSY = {409: {"model": ErrorResponse, "description": "Profile is being written by a live session or another request"}}


@router.get("", response_model=ProfileList)
async def list_profiles(
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Profiles per page"),
):
    """List saved browser profiles, latest saved first. Cookie and storage values are never returned."""
    found, total = await profiles.list_profiles(page=page, limit=limit)
    return ProfileList(profiles=found, **paging(total, page, limit))


@router.put("/{name}", response_model=ProfileInfo, responses=_BUSY)
async def save_profile(name: ProfileName, req: SaveProfileRequest):
    """Create or replace a profile from cookies and local storage you already have."""
    cookies = [
        {
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": c.path,
            "expires": c.expires if c.expires >= 0 else -1,
            "httpOnly": c.http_only,
            "secure": c.secure,
            "sameSite": c.same_site,
        }
        for c in req.cookies
    ]
    origins = [{"origin": origin, "localStorage": [{"name": k, "value": v} for k, v in items.items()]} for origin, items in req.local_storage.items()]
    return await profiles.put(name, {"cookies": cookies, "origins": origins}, req.description)


@router.get("/{name}", response_model=ProfileInfo, responses=_NOT_FOUND)
async def get_profile(name: ProfileName):
    """Get a profile's metadata: its sites, counts and save time, not its secrets."""
    return await profiles.info(name)


@router.delete("/{name}", responses={**_NOT_FOUND, **_BUSY})
async def delete_profile(name: ProfileName):
    """Delete a profile and its saved cookies and storage."""
    if not await profiles.delete(name):
        raise PawgrabError.not_found(name, "Profile")
    return {"success": True, "name": name}
