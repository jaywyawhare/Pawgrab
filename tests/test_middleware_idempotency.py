import hashlib
import json
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from pawgrab.middleware.idempotency import IDEMPOTENT_PATHS, IdempotencyMiddleware
from tests.conftest import FakeRedis


def _make_app():
    app = FastAPI()
    app.add_middleware(IdempotencyMiddleware)

    @app.post("/crawl")
    async def crawl():
        return {"job_id": "newjob12345", "status": "queued"}

    @app.post("/other")
    async def other():
        return {"result": "not idempotent"}

    return app


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


def _key(idem: str, auth: str) -> str:
    client_id = hashlib.sha256(auth.encode()).hexdigest()[:16]
    return f"pawgrab:idempotency:/crawl:{client_id}:{idem}"


def _counting_app(handler):
    app = FastAPI()
    app.add_middleware(IdempotencyMiddleware)
    app.post("/crawl")(handler)
    return app


async def _post(app, fake, key="k", body=None, **headers):
    with patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, return_value=fake):
        async with _client(app) as client:
            return await client.post("/crawl", headers={"Idempotency-Key": key, **headers}, json=body)


_IN_PROGRESS = json.dumps({"state": "in_progress", "body_hash": hashlib.sha256(b"").hexdigest()[:16]})


async def test_non_idempotent_path_passes_through():
    app = _make_app()
    async with _client(app) as client:
        resp = await client.post("/other", headers={"Idempotency-Key": "key1"})
    assert resp.status_code == 200
    assert resp.json()["result"] == "not idempotent"


async def test_no_idempotency_key_passes_through():
    app = _make_app()
    async with _client(app) as client:
        resp = await client.post("/crawl")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == "newjob12345"


async def test_redis_unavailable_passes_through():
    app = _make_app()
    with patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, side_effect=Exception("no redis")):
        async with _client(app) as client:
            resp = await client.post("/crawl", headers={"Idempotency-Key": "key1"})
    assert resp.status_code == 200


async def test_cache_miss_processes_request():
    resp = await _post(_make_app(), FakeRedis(), "my-idem-key")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == "newjob12345"


async def test_cache_hit_replays_cached_response():
    auth = "Bearer tok"
    done = json.dumps({"state": "done", "status_code": 200, "body": {"job_id": "cached123", "status": "queued"}})
    resp = await _post(_make_app(), FakeRedis({_key("replay-key", auth): done}), "replay-key", Authorization=auth)
    assert resp.status_code == 200
    assert resp.json()["job_id"] == "cached123"
    assert resp.headers.get("x-idempotency-replay") == "true"


async def test_idempotency_key_scoped_to_client():
    app, fake = _make_app(), FakeRedis()
    for auth in ("Bearer token_a", "Bearer token_b"):
        assert (await _post(app, fake, "same-key", Authorization=auth)).status_code == 200


async def test_same_key_different_body_conflicts():
    app, fake = _make_app(), FakeRedis()
    assert (await _post(app, fake, body={"url": "a"})).status_code == 200
    assert (await _post(app, fake, body={"url": "b"})).status_code == 422


async def test_in_flight_request_conflicts():
    auth = "Bearer tok"
    resp = await _post(_make_app(), FakeRedis({_key("busy", auth): _IN_PROGRESS}), "busy", Authorization=auth)
    assert resp.status_code == 409


async def test_claim_that_vanishes_before_the_read_is_retried():
    """SET NX fails, then the other request releases its claim: run the request, don't replay null."""

    class Racy(FakeRedis):
        async def get(self, key):
            self.data.pop(key, None)
            return None

    app = _make_app()
    resp = await _post(app, Racy({_key("k", "Bearer t"): "{}"}), Authorization="Bearer t")
    assert (resp.status_code, resp.json()) == (200, {"job_id": "newjob12345", "status": "queued"})


async def test_crash_releases_the_key():
    calls = []

    async def handler():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return {"job_id": "second"}

    app, fake = _counting_app(handler), FakeRedis()
    assert (await _post(app, fake)).status_code == 500
    assert (await _post(app, fake)).json() == {"job_id": "second"}


async def test_redis_failure_on_first_command_passes_through():
    """get_redis() connects lazily, so an outage shows up on the first command, not there."""

    class Down(FakeRedis):
        async def set(self, *args, **kwargs):
            raise ConnectionError("refused")

    assert (await _post(_make_app(), Down())).json()["job_id"] == "newjob12345"


async def test_conflicts_use_the_standard_error_envelope():
    resp = await _post(_make_app(), FakeRedis({_key("k", "Bearer t"): _IN_PROGRESS}), Authorization="Bearer t")
    body = resp.json()
    assert (resp.status_code, body["success"], body["code"]) == (409, False, "validation_error")


async def test_oversized_key_is_refused():
    assert (await _post(_make_app(), FakeRedis(), key="k" * 300)).status_code == 400


async def test_batch_extract_is_idempotent():
    assert "/batch/extract" in IDEMPOTENT_PATHS
