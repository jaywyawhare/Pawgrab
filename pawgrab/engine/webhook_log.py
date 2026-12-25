from __future__ import annotations

import time
import uuid

import orjson
import structlog
from redis.exceptions import RedisError

from pawgrab.engine import access
from pawgrab.queue import manager

logger = structlog.get_logger()
PENDING, DELIVERED, RETRYING, FAILED = "pending", "delivered", "retrying", "failed"
_KEEP_S = 7 * 86400
_MAX_LISTED = 1000
_MAX_ATTEMPTS_KEPT = 20
_MAX_DUE = 50
_RETRY_KEY = "pawgrab:webhooks:retry"


def _key(delivery_id: str) -> str:
    return f"pawgrab:webhook:{delivery_id}"


def _index(owner: str) -> str:
    return "pawgrab:webhooks" + (f":of:{owner}" if owner else "")


def _busy_key(delivery_id: str) -> str:
    return f"{_key(delivery_id)}:busy"


def new(url: str, payload: dict, owner: str) -> dict:
    """A delivery that has not been attempted yet."""
    return {
        "id": uuid.uuid4().hex[:16],
        "url": url,
        "payload": payload,
        "owner": owner,
        "status": PENDING,
        "attempts": [],
        "retry_round": 0,
        "created_at": int(time.time()),
        "next_attempt_at": None,
    }


async def start(delivery: dict, lease_s: float) -> bool:
    """Claim a delivery and store it before it is attempted, so that it is picked up again if this process dies.

    @param lease_s float - seconds after which the attempt counts as lost
    @return bool - False if another process is sending it
    """
    try:
        redis = await manager.get_redis()
        if not await redis.set(_busy_key(delivery["id"]), "1", nx=True, ex=int(lease_s)):
            return False
        if stored := await redis.get(_key(delivery["id"])):
            delivery["attempts"] = orjson.loads(stored)["attempts"]
        if not delivery["attempts"]:
            for index in {_index(""), _index(delivery["owner"])}:
                await redis.lpush(index, delivery["id"])
                await redis.ltrim(index, 0, _MAX_LISTED - 1)
                await redis.expire(index, _KEEP_S)
        await redis.set(_key(delivery["id"]), orjson.dumps(delivery).decode(), ex=_KEEP_S)
        await redis.zadd(_RETRY_KEY, {delivery["id"]: time.time() + lease_s})
    except (RedisError, OSError) as exc:
        logger.warning("webhook_log_unavailable", delivery_id=delivery["id"], error=str(exc))
    return True


async def finish(delivery: dict, status: str, *, retry_in: float | None = None) -> None:
    """Store how a delivery went.

    @param retry_in float - seconds until the worker tries it again
    """
    delivery["status"] = status
    delivery["attempts"] = delivery["attempts"][-_MAX_ATTEMPTS_KEPT:]
    delivery["next_attempt_at"] = int(time.time() + retry_in) if retry_in is not None else None
    try:
        redis = await manager.get_redis()
        await redis.set(_key(delivery["id"]), orjson.dumps(delivery).decode(), ex=_KEEP_S)
        if retry_in is None:
            await redis.zrem(_RETRY_KEY, delivery["id"])
        else:
            await redis.zadd(_RETRY_KEY, {delivery["id"]: delivery["next_attempt_at"]})
        await redis.delete(_busy_key(delivery["id"]))
    except (RedisError, OSError) as exc:
        logger.warning("webhook_log_unavailable", delivery_id=delivery["id"], error=str(exc))


async def claim_due() -> list[dict]:
    """Take the deliveries whose next attempt is due, each for one caller only."""
    redis = await manager.get_redis()
    due = []
    for delivery_id in await redis.zrangebyscore(_RETRY_KEY, 0, time.time(), start=0, num=_MAX_DUE):
        if await redis.zrem(_RETRY_KEY, delivery_id) and (raw := await redis.get(_key(delivery_id))):
            due.append(orjson.loads(raw))
    return due


async def get(delivery_id: str) -> dict | None:
    """A delivery the caller may see, or None."""
    redis = await manager.get_redis()
    raw = await redis.get(_key(delivery_id))
    delivery = orjson.loads(raw) if raw else None
    return delivery if delivery and access.owns(delivery["owner"]) else None


async def search(*, job_id: str | None = None, status: str | None = None, page: int = 1, limit: int = 50) -> tuple[list[dict], int]:
    """The caller's deliveries, newest first.

    @return tuple - one page of deliveries, and how many matched in all
    """
    redis = await manager.get_redis()
    pipe = redis.pipeline()
    for delivery_id in dict.fromkeys(await redis.lrange(_index(access.owner_id()), 0, _MAX_LISTED - 1)):
        pipe.get(_key(delivery_id))
    found = [orjson.loads(raw) for raw in await pipe.execute() if raw]
    found = [d for d in found if (job_id is None or d["payload"]["job_id"] == job_id) and (status is None or d["status"] == status)]
    return found[(page - 1) * limit : page * limit], len(found)
