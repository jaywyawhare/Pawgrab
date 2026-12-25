from __future__ import annotations

from collections.abc import Collection

import structlog
from fastapi import Request
from redis.exceptions import RedisError

from pawgrab.engine import access, api_keys
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.utils.auth import bearer_token, error_response, is_api_key

logger = structlog.get_logger()
ADMIN_GROUPS = frozenset({"keys", "metrics", "proxy"})
_ADMIN_ROUTES = frozenset({("DELETE", "/index/{domain}")})
_OPEN_GROUPS = frozenset({"health"})
_OPEN_ROUTES = frozenset({"/usage/{client_key}"})
_WORKING_GETS = ("/r/", "/s/")


def _group(tags: list | None) -> str:
    """Name of an endpoint group: the first tag of its routes."""
    return str(tags[0]).lower() if tags else ""


def grantable_scopes(app) -> set[str]:
    """Endpoint groups that a key can be given."""
    operations = [operation for path in app.openapi()["paths"].values() for operation in path.values()]
    return {_group(operation.get("tags")) for operation in operations} - ADMIN_GROUPS - _OPEN_GROUPS - {""}


async def require_scope(request: Request) -> None:
    """Refuse a managed key on endpoints outside its scopes; untagged and admin endpoints are always refused."""
    key = access.current()
    route = request.scope.get("route")
    path = getattr(route, "path", "")
    group = _group(getattr(route, "tags", None))
    if key is None or group in _OPEN_GROUPS or path in _OPEN_ROUTES:
        return
    if not group or group in ADMIN_GROUPS or (request.method, path) in _ADMIN_ROUTES:
        raise PawgrabError(403, ErrorCode.INSUFFICIENT_SCOPE, "This endpoint needs the admin key")
    if key.scopes and group not in key.scopes:
        raise PawgrabError(403, ErrorCode.INSUFFICIENT_SCOPE, f"This API key lacks the '{group}' scope")


class KeyAccessMiddleware:
    def __init__(self, app, public_paths: Collection[str] = ()) -> None:
        self.app = app
        self._public_paths = public_paths
        self._running: dict[str, int] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self._public_paths:
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        token = bearer_token(request)
        try:
            key = None if is_api_key(token) else await api_keys.authenticate(token)
        except (RedisError, OSError) as exc:
            logger.error("api_key_lookup_failed", error=str(exc))
            unavailable = PawgrabError.queue_unavailable()
            await error_response(request, unavailable.status_code, unavailable.code, unavailable.message)(scope, receive, send)
            return
        request.state.api_key = key
        with access.acting_as(key):
            if key is None or not key.max_concurrency or (request.method == "GET" and not scope["path"].startswith(_WORKING_GETS)):
                await self.app(scope, receive, send)
                return
            if self._running.get(key.id, 0) >= key.max_concurrency:
                message = f"This API key already has {key.max_concurrency} request(s) in progress"
                await error_response(request, 429, ErrorCode.RATE_LIMITED, message, headers={"Retry-After": "1"})(scope, receive, send)
                return
            self._running[key.id] = self._running.get(key.id, 0) + 1
            try:
                await self.app(scope, receive, send)
            finally:
                self._running[key.id] -= 1
                if not self._running[key.id]:
                    del self._running[key.id]
