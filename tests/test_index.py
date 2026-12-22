from unittest.mock import AsyncMock, patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from pawgrab.engine import index as index_engine
from tests.conftest import FakeRedis


@pytest.fixture(autouse=True)
def _memory_store(monkeypatch):
    """Force the in-memory fallback (no Redis) and clear it per test."""
    index_engine._local.clear()
    monkeypatch.setattr(index_engine, "_redis", AsyncMock(return_value=None))
    yield
    index_engine._local.clear()


async def test_upsert_and_search():
    await index_engine.upsert("https://a.com/pricing", "Pricing plans: pro is $20 per month", "Pricing")
    await index_engine.upsert("https://a.com/blog", "A blog post about cats and dogs", "Blog")
    hits = await index_engine.search("pricing per month", k=5)
    assert hits
    assert hits[0]["url"] == "https://a.com/pricing"
    assert hits[0]["score"] > 0


async def test_upsert_skips_unchanged():
    assert await index_engine.upsert("https://a.com/x", "same content here") is True
    assert await index_engine.upsert("https://a.com/x", "same content here") is False
    assert await index_engine.upsert("https://a.com/x", "new content now") is True


async def test_stats_counts_entries():
    await index_engine.upsert("https://a.com/1", "one two three")
    await index_engine.upsert("https://a.com/2", "four five six")
    stats = await index_engine.stats()
    assert stats["entries"] == 2
    assert stats["store"] == "memory"


async def test_delete_domain():
    await index_engine.upsert("https://a.com/1", "alpha content")
    await index_engine.upsert("https://b.com/1", "beta content")
    removed = await index_engine.delete_domain("a.com")
    assert removed == 1
    stats = await index_engine.stats()
    assert stats["entries"] == 1


async def test_disabled_index_skips(monkeypatch):
    monkeypatch.setattr(index_engine.settings, "index_enabled", False)
    assert await index_engine.upsert("https://a.com/x", "content") is False


async def test_index_search_endpoint(client):
    await index_engine.upsert("https://a.com/docs", "documentation for the api reference", "Docs")
    with patch("pawgrab.engine.index._redis", new_callable=AsyncMock, return_value=None):
        resp = await client.post("/index/search", json={"query": "api documentation", "k": 3})
    data = resp.json()
    assert resp.status_code == 200
    assert data["total"] >= 1
    assert data["hits"][0]["url"] == "https://a.com/docs"


async def test_index_stats_endpoint(client):
    resp = await client.get("/index/stats")
    assert resp.status_code == 200
    assert "entries" in resp.json()


async def test_url_with_credentials_is_not_indexed():
    assert await index_engine.upsert("https://user:pass@a.com/x", "private content") is False
    assert index_engine._local == {}


@pytest.fixture
def index_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(index_engine, "_redis", AsyncMock(return_value=redis))
    return redis


async def test_redis_index_holds_its_cap(index_redis, monkeypatch):
    monkeypatch.setattr(index_engine.settings, "index_max_entries", 10)
    for i in range(40):
        await index_engine.upsert(f"https://a.com/{i}", f"page {i}")
    assert (await index_engine.stats())["entries"] <= 10
    assert sum(k.startswith("pawgrab:index:") and k != index_engine._KEYSET for k in index_redis.data) <= 10


async def test_redis_search_batches_reads_and_prunes_expired(index_redis):
    for i in range(60):
        await index_engine.upsert(f"https://a.com/{i}", f"content about topic{i}")
    index_redis.data.pop(index_engine._key("https://a.com/3"))
    hits = await index_engine.search("topic7", k=3)
    assert hits[0]["url"] == "https://a.com/7"
    assert index_redis.round_trips == 2
    assert (await index_engine.stats())["entries"] == 59


async def test_unreachable_redis_falls_back_to_memory(monkeypatch):
    class Down:
        def __getattr__(self, name):
            async def fail(*a, **k):
                raise RedisConnectionError("down")

            return fail

    monkeypatch.setattr(index_engine, "_redis", AsyncMock(return_value=Down()))
    assert await index_engine.upsert("https://a.com/x", "hello world") is True
    assert (await index_engine.get("https://a.com/x"))["markdown"] == "hello world"
    assert (await index_engine.search("hello"))[0]["url"] == "https://a.com/x"
    assert (await index_engine.stats())["store"] == "memory"


async def test_search_never_holds_the_whole_index(index_redis, monkeypatch):
    for i in range(300):
        await index_engine.upsert(f"https://a.com/{i}", f"filler page{i} " * 50 + ("needle " * (i % 7)))
    held = []
    real = index_engine._term_counts
    monkeypatch.setattr(index_engine, "_term_counts", lambda pattern, pages: held.append(len(pages)) or real(pattern, pages))
    hits = await index_engine.search("needle", k=5, include_content=True)
    assert max(held) <= index_engine._READ_BATCH
    assert [int(hit["url"].rsplit("/", 1)[1]) % 7 for hit in hits] == [6] * 5
    assert all("needle" in hit["markdown"] for hit in hits)


async def test_scores_match_plain_bm25_ordering():
    await index_engine.upsert("https://a.com/1", "日本語の料金 pricing")
    await index_engine.upsert("https://a.com/2", "nothing relevant in here")
    assert [hit["url"] for hit in await index_engine.search("Pricing 料")] == ["https://a.com/1"]
    assert await index_engine.search("!!!") == []
