from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

import orjson
import structlog

from pawgrab.config import settings
from pawgrab.engine import profiles
from pawgrab.engine.access import ApiKey
from pawgrab.queue import manager

logger = structlog.get_logger()
MAX_KEYS = 1000
_KEYS_SET = "pawgrab:api_keys"
_TOKEN_RE = re.compile(r"^pgk_([0-9a-f]{12})_[A-Za-z0-9_-]{43}$")


def _key(key_id: str) -> str:
    return f"pawgrab:api_key:{key_id}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _decode(data: dict) -> ApiKey:
    return ApiKey(
        id=data["id"],
        name=data.get("name", ""),
        scopes=tuple(orjson.loads(data.get("scopes") or "[]")),
        allowed_domains=tuple(orjson.loads(data.get("allowed_domains") or "[]")),
        blocked_domains=tuple(orjson.loads(data.get("blocked_domains") or "[]")),
        rate_limit_rpm=int(data.get("rate_limit_rpm") or 0) or None,
        max_concurrency=int(data.get("max_concurrency") or 0) or None,
        created_at=int(data.get("created_at") or 0),
        expires_at=int(data.get("expires_at") or 0) or None,
    )


async def create(
    *,
    name: str,
    scopes: list[str],
    allowed_domains: list[str],
    blocked_domains: list[str],
    rate_limit_rpm: int | None,
    max_concurrency: int | None,
    expires_at: int | None,
) -> tuple[ApiKey, str]:
    """Store a new key; only the digest of its token is kept.

    @return tuple - the key, and the token to give to its user
    """
    redis = await manager.get_redis()
    if await redis.scard(_KEYS_SET) >= MAX_KEYS:
        raise ValueError(f"no more than {MAX_KEYS} keys can exist; revoke one first")
    key_id = secrets.token_hex(6)
    token = f"pgk_{key_id}_{secrets.token_urlsafe(32)}"
    data = {
        "id": key_id,
        "name": name,
        "digest": _digest(token),
        "scopes": orjson.dumps(scopes).decode(),
        "allowed_domains": orjson.dumps(allowed_domains).decode(),
        "blocked_domains": orjson.dumps(blocked_domains).decode(),
        "rate_limit_rpm": rate_limit_rpm or 0,
        "max_concurrency": max_concurrency or 0,
        "created_at": int(time.time()),
        "expires_at": expires_at or 0,
    }
    await redis.hset(_key(key_id), mapping=data)
    await redis.sadd(_KEYS_SET, key_id)
    logger.info("api_key_created", key_id=key_id)
    return _decode({name: str(value) for name, value in data.items()}), token


async def authenticate(token: str) -> ApiKey | None:
    """The live key a token belongs to, or None."""
    match = _TOKEN_RE.match(token)
    if not match:
        return None
    redis = await manager.get_redis()
    data = await redis.hgetall(_key(match[1]))
    if not data or not hmac.compare_digest(data.get("digest", ""), _digest(token)):
        return None
    key = _decode(data)
    return None if key.expired else key


async def get(key_id: str) -> ApiKey | None:
    """A key by its id, unless it was revoked or has expired."""
    redis = await manager.get_redis()
    data = await redis.hgetall(_key(key_id))
    key = _decode(data) if data else None
    return None if key is None or key.expired else key


async def list_all() -> list[ApiKey]:
    """Every stored key, newest first, expired ones included."""
    return sorted(map(_decode, await manager.load_listed(_KEYS_SET, _key)), key=lambda k: k.created_at, reverse=True)


async def revoke(key_id: str) -> bool:
    """Delete a key with its saved browser profiles, and cancel the jobs it has running; False when it did not exist."""
    redis = await manager.get_redis()
    deleted = await redis.delete(_key(key_id))
    await redis.srem(_KEYS_SET, key_id)
    if not deleted:
        return False
    cancelled = await manager.cancel_jobs_of(key_id)
    await profiles.delete_all_of(key_id)
    logger.info("api_key_revoked", key_id=key_id, cancelled_jobs=cancelled)
    return True


def webhook_secret(key_id: str | None) -> str:
    """Secret that signs the webhooks of a key; each key has its own, so none can forge another's."""
    if not key_id or not settings.webhook_secret:
        return settings.webhook_secret
    return hmac.new(settings.webhook_secret.encode(), f"webhook:{key_id}".encode(), hashlib.sha256).hexdigest()
