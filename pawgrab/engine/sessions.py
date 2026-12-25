from __future__ import annotations

import time
import uuid
from urllib.parse import urlparse

import orjson
import structlog
from redis.exceptions import WatchError

from pawgrab.engine import access
from pawgrab.utils.url_safety import site_of

logger = structlog.get_logger()
_SESSION_TTL = 3600


async def _get_redis():
    from pawgrab.queue.manager import get_redis

    return await get_redis()


def _key(session_id: str) -> str:
    return f"pawgrab:session:{session_id}"


async def _is_mine(redis, key: str) -> bool:
    return access.current() is None or access.owns(await redis.hget(key, "owner"))


async def create_session(*, ttl: int = _SESSION_TTL) -> str:
    """Create a session.
    @return str - its id
    """
    session_id = uuid.uuid4().hex[:16]
    redis = await _get_redis()
    now = str(int(time.time()))
    data = {
        "session_id": session_id,
        "cookies": "{}",
        "local_storage": "{}",
        "headers": "{}",
        "created_at": now,
        "last_used": now,
        "owner": access.owner_id(),
    }
    key = _key(session_id)
    await redis.hset(key, mapping=data)
    await redis.expire(key, ttl)
    logger.info("session_created", session_id=session_id, ttl=ttl)
    return session_id


async def get_session(session_id: str) -> dict | None:
    """Session data, or None when it does not exist."""
    redis = await _get_redis()
    key = _key(session_id)
    data = await redis.hgetall(key)
    if not data or not access.owns(data.get("owner")):
        return None
    await redis.eval(_UPDATE_SESSION_SCRIPT, 1, key, "last_used", str(int(time.time())))
    own_cookies = orjson.loads(data.get("cookies", "{}"))
    site_cookies = orjson.loads(data.get("site_cookies", "{}"))
    return {
        "session_id": data.get("session_id", session_id),
        "cookies": {**{k: v for jar in site_cookies.values() for k, v in jar.items()}, **own_cookies},
        "own_cookies": own_cookies,
        "site_cookies": site_cookies,
        "local_storage": orjson.loads(data.get("local_storage", "{}")),
        "headers": orjson.loads(data.get("headers", "{}")),
        "created_at": int(data.get("created_at", 0)),
        "last_used": int(time.time()),
    }


def cookies_for_url(session: dict, url: str) -> dict[str, str]:
    """Session cookies to send to a URL: the caller's own, plus those its site set earlier."""
    site = site_of(urlparse(url).hostname or "")
    return {**session["own_cookies"], **session["site_cookies"].get(site, {})}


_UPDATE_SESSION_SCRIPT = """
local key = KEYS[1]
if redis.call('EXISTS', key) == 0 then return 0 end
local i = 1
while i <= #ARGV do
    redis.call('HSET', key, ARGV[i], ARGV[i+1])
    i = i + 2
end
return 1
"""


async def update_session(session_id: str, *, cookies: dict | None = None, local_storage: dict | None = None, headers: dict | None = None) -> bool:
    """Update a session atomically; False when it does not exist."""
    redis = await _get_redis()
    key = _key(session_id)
    if not await _is_mine(redis, key):
        return False
    updates = {"last_used": str(int(time.time()))}
    if cookies is not None:
        updates["cookies"] = orjson.dumps(cookies).decode()
        updates["site_cookies"] = "{}"
    if local_storage is not None:
        updates["local_storage"] = orjson.dumps(local_storage).decode()
    if headers is not None:
        updates["headers"] = orjson.dumps(headers).decode()
    argv = [item for pair in updates.items() for item in pair]
    result = await redis.eval(_UPDATE_SESSION_SCRIPT, 1, key, *argv)
    return bool(result)


async def delete_session(session_id: str) -> bool:
    """Delete a session; False when it did not exist."""
    redis = await _get_redis()
    if not await _is_mine(redis, _key(session_id)):
        return False
    return bool(await redis.delete(_key(session_id)))


async def merge_cookies_for_session(session_id: str, new_cookies: dict, *, url: str | None = None) -> None:
    """Merge cookies into a session atomically.
    @param url str - page that set them; they only go back to its site
    """
    redis = await _get_redis()
    key = _key(session_id)
    async with redis.pipeline(transaction=True) as pipe:
        while True:
            try:
                await pipe.watch(key)
                if not await pipe.exists(key):
                    return
                field = "site_cookies" if url else "cookies"
                raw = await pipe.hget(key, field)
                existing = orjson.loads(raw) if raw else {}
                jar = existing.setdefault(site_of(urlparse(url).hostname or ""), {}) if url else existing
                jar.update(new_cookies)
                pipe.multi()
                pipe.hset(key, field, orjson.dumps(existing).decode())
                await pipe.execute()
                break
            except WatchError:
                continue
