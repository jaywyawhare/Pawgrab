from __future__ import annotations

import base64
import hashlib
import os
import time
import uuid
from functools import lru_cache
from urllib.parse import urlsplit

import orjson
import structlog
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pawgrab.config import settings
from pawgrab.engine import access
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.queue import manager

logger = structlog.get_logger()

_MAX_PROFILES = 500
_MAX_STATE_BYTES = 2_000_000
_WRITE_LOCK_S = 30


def _scoped(kind: str) -> str:
    """Storage prefix that only the caller's API key uses."""
    owner = access.owner_id()
    return f"pawgrab:{kind}:of:{owner}" if owner else f"pawgrab:{kind}"


def _index() -> str:
    return _scoped("profiles")


def _key(name: str) -> str:
    return f"{_scoped('profile')}:{name}"


def _lock_key(name: str) -> str:
    return f"{_key(name)}:lock"


@lru_cache(maxsize=2)
def _cipher(passphrase: str) -> AESGCM:
    """The cipher for a passphrase; deriving its key is slow on purpose."""
    return AESGCM(hashlib.scrypt(passphrase.encode(), salt=b"pawgrab.profiles", n=2**14, r=8, p=1, dklen=32))


def _seal(name: str, raw: bytes) -> tuple[str, bool]:
    """Encode a state for storage.
    @return tuple - (text, whether it is encrypted)
    """
    passphrase = settings.profile_encryption_key
    if not passphrase:
        return raw.decode(), False
    nonce = os.urandom(12)
    return base64.b64encode(nonce + _cipher(passphrase).encrypt(nonce, raw, name.encode())).decode(), True


def _unseal(name: str, data: dict) -> dict:
    if data["encrypted"] != "1":
        return orjson.loads(data["state"])
    try:
        sealed = base64.b64decode(data["state"])
        return orjson.loads(_cipher(settings.profile_encryption_key).decrypt(sealed[:12], sealed[12:], name.encode()))
    except InvalidTag:
        raise PawgrabError(409, ErrorCode.PROFILE_UNREADABLE, f"Profile '{name}' was encrypted with a different PAWGRAB_PROFILE_ENCRYPTION_KEY") from None


async def lock(name: str, ttl: int = _WRITE_LOCK_S) -> str:
    """Become the only writer of a profile, or raise a 409.
    @return str - token for unlock
    """
    token = uuid.uuid4().hex
    redis = await manager.get_redis()
    if not await redis.set(_lock_key(name), token, nx=True, ex=ttl):
        raise PawgrabError(409, ErrorCode.PROFILE_BUSY, f"Profile '{name}' is being written by another session or request")
    return token


async def renew(name: str, token: str, ttl: int) -> None:
    """Keep a lock, taking it back if it expired and nobody else has it."""
    redis = await manager.get_redis()
    if await redis.get(_lock_key(name)) == token:
        await redis.expire(_lock_key(name), ttl)
    else:
        await redis.set(_lock_key(name), token, nx=True, ex=ttl)


async def unlock(name: str, token: str) -> None:
    redis = await manager.get_redis()
    if await redis.get(_lock_key(name)) == token:
        await redis.delete(_lock_key(name))


async def load(name: str, *, missing_ok: bool = False) -> dict | None:
    """The browser state of a profile: cookies, and local storage per origin."""
    redis = await manager.get_redis()
    data = await redis.hgetall(_key(name))
    if not data:
        if missing_ok:
            return None
        raise PawgrabError.not_found(name, "Profile")
    return _unseal(name, data)


async def save(name: str, state: dict, token: str, *, description: str | None = None) -> None:
    """Store a profile's state; the caller holds its lock."""
    redis = await manager.get_redis()
    if await redis.get(_lock_key(name)) != token:
        raise PawgrabError(409, ErrorCode.PROFILE_BUSY, f"The lock on profile '{name}' was lost")
    state = {"cookies": state.get("cookies", []), "origins": [o for o in state.get("origins", []) if o["origin"].startswith(("http://", "https://"))]}
    raw = orjson.dumps(state)
    if len(raw) > _MAX_STATE_BYTES:
        raise PawgrabError(413, ErrorCode.VALIDATION_ERROR, f"Profile state is larger than {_MAX_STATE_BYTES} bytes")
    key, now = _key(name), int(time.time())
    if not await redis.exists(key):
        if await redis.zcard(_index()) >= _MAX_PROFILES:
            raise PawgrabError(409, ErrorCode.VALIDATION_ERROR, f"The limit of {_MAX_PROFILES} profiles is reached; delete one first")
        await redis.hset(key, mapping={"created_at": now})
    sealed, encrypted = _seal(name, raw)
    domains = {c["domain"].lstrip(".") for c in state["cookies"]} | {urlsplit(o["origin"]).hostname or "" for o in state["origins"]}
    fields = {
        "state": sealed,
        "encrypted": int(encrypted),
        "domains": orjson.dumps(sorted(domains)).decode(),
        "cookie_count": len(state["cookies"]),
        "local_storage_count": sum(len(o["localStorage"]) for o in state["origins"]),
        "size_bytes": len(raw),
        "saved_at": now,
    }
    if description is not None:
        fields["description"] = description
    await redis.hset(key, mapping=fields)
    await redis.zadd(_index(), {name: now})
    logger.info("profile_saved", profile=name, cookies=fields["cookie_count"], encrypted=encrypted)


async def put(name: str, state: dict, description: str = "") -> dict:
    """Create or replace a profile.
    @return dict - its metadata
    """
    token = await lock(name)
    try:
        await save(name, state, token, description=description)
    finally:
        await unlock(name, token)
    return await info(name)


async def delete(name: str) -> bool:
    """Delete a profile that nothing is writing to; False when it did not exist."""
    token = await lock(name)
    try:
        redis = await manager.get_redis()
        await redis.zrem(_index(), name)
        return bool(await redis.delete(_key(name)))
    finally:
        await unlock(name, token)


async def delete_all_of(owner: str) -> None:
    """Delete the profiles of a revoked API key."""
    redis = await manager.get_redis()
    with access.acting_as(access.ApiKey(id=owner)):
        names = await redis.zrevrange(_index(), 0, -1)
        await redis.delete(_index(), *map(_key, names))


async def info(name: str) -> dict:
    """Metadata of a profile, without its cookies or storage values."""
    redis = await manager.get_redis()
    fields = ("domains", "description", "encrypted", "cookie_count", "local_storage_count", "size_bytes", "created_at", "saved_at")
    values = dict(zip(fields, await redis.hmget(_key(name), *fields), strict=True))
    if values["saved_at"] is None:
        raise PawgrabError.not_found(name, "Profile")
    return {
        "name": name,
        "description": values["description"] or "",
        "domains": orjson.loads(values["domains"]),
        "encrypted": values["encrypted"] == "1",
        "in_use": bool(await redis.exists(_lock_key(name))),
        **{field: int(values[field]) for field in fields[3:]},
    }


async def list_profiles(*, page: int = 1, limit: int = 50) -> tuple[list[dict], int]:
    """Metadata of saved profiles, latest saved first.
    @return tuple - (profiles, total number of profiles)
    """
    redis = await manager.get_redis()
    start = (page - 1) * limit
    found = []
    for name in await redis.zrevrange(_index(), start, start + limit - 1):
        try:
            found.append(await info(name))
        except PawgrabError:
            await redis.zrem(_index(), name)
    return found, await redis.zcard(_index())


def cookies_for_url(state: dict, url: str) -> dict[str, str]:
    """The profile's cookies that a browser would send to a URL."""
    parts = urlsplit(url)
    host, path, now = (parts.hostname or "").lower(), parts.path or "/", time.time()
    found = {}
    for cookie in sorted(state["cookies"], key=lambda c: len(c["path"])):
        domain, scope = cookie["domain"].lower(), cookie["path"].rstrip("/") + "/"
        if host != domain.lstrip(".") and not (domain.startswith(".") and host.endswith(domain)):
            continue
        if not (path + "/").startswith(scope) or (cookie["secure"] and parts.scheme != "https") or 0 <= cookie["expires"] <= now:
            continue
        found[cookie["name"]] = cookie["value"]
    return found


class ProfilePool:
    def __init__(self, pool, state: dict):
        self._pool = pool
        self._state = state

    def __getattr__(self, name: str):
        return getattr(self._pool, name)

    def cookies_for(self, url: str) -> dict[str, str]:
        """The profile's cookies that a browser would send to a URL."""
        return cookies_for_url(self._state, url)

    async def new_isolated_page(self, **kwargs):
        """Open a page whose context starts with the profile's state."""
        return await self._pool.new_isolated_page(**kwargs, storage_state=self._state)

    async def acquire(self, timeout: float = 30.0):
        return await self.new_isolated_page()

    async def release(self, page) -> None:
        await self._pool.release_isolated_page(page)

    async def replace_with_proxied_page(self, old_page, proxy_url: str, geolocation: dict | None = None):
        await self._pool.release_isolated_page(old_page)
        return await self.new_isolated_page(proxy_url=proxy_url, geolocation=geolocation)


async def apply(name: str, url: str, *, browser_pool, wait_for_js: bool | None, cookies: dict[str, str] | None) -> tuple:
    """Prepare a fetch to use a profile: in the browser when there is one, else with its matching cookies.
    @return tuple - (browser pool, wait_for_js, cookies)
    """
    state = await load(name)
    if browser_pool is not None:
        browser_pool = ProfilePool(browser_pool, state)
        if wait_for_js is not False:
            return browser_pool, True, cookies
    return browser_pool, wait_for_js, {**cookies_for_url(state, url), **(cookies or {})} or None
