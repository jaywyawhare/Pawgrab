import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import pawgrab.engine.storage as storage_mod
from pawgrab.engine.fetcher import FetchResult
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.storage import FilesystemStorage, S3Storage, persist_result


@pytest.fixture
def tmp_storage(tmp_path):
    return FilesystemStorage(base_dir=str(tmp_path))


class TestFilesystemStorage:
    async def test_store_creates_file(self, tmp_storage):
        location = await tmp_storage.store("test_key", {"data": "value"})
        assert Path(location).exists()

    async def test_store_and_retrieve(self, tmp_storage):
        await tmp_storage.store("mykey", {"foo": "bar", "count": 42})
        assert await tmp_storage.retrieve("mykey") == {"foo": "bar", "count": 42}

    async def test_retrieve_nonexistent_returns_none(self, tmp_storage):
        assert await tmp_storage.retrieve("nonexistent") is None

    async def test_prefix_isolation(self, tmp_storage, tmp_path):
        await tmp_storage.store("key1", {"x": 1}, prefix="scrape")
        assert await tmp_storage.retrieve("key1", prefix="scrape") == {"x": 1}
        assert await tmp_storage.retrieve("key1", prefix="extract") is None
        assert (tmp_path / "scrape").is_dir()

    async def test_list_keys_empty(self, tmp_storage):
        assert await tmp_storage.list_keys() == []

    async def test_list_keys(self, tmp_storage):
        await tmp_storage.store("key_a", {"a": 1})
        await tmp_storage.store("key_b", {"b": 2})
        keys = await tmp_storage.list_keys()
        assert "key_a" in keys
        assert "key_b" in keys

    async def test_list_keys_with_prefix(self, tmp_storage):
        await tmp_storage.store("k1", {"x": 1}, prefix="crawl")
        await tmp_storage.store("k2", {"y": 2})
        crawl_keys = await tmp_storage.list_keys(prefix="crawl")
        root_keys = await tmp_storage.list_keys()
        assert "k1" in crawl_keys
        assert "k1" not in root_keys
        assert "k2" in root_keys

    async def test_delete_existing(self, tmp_storage):
        await tmp_storage.store("del_key", {"data": "remove"})
        assert await tmp_storage.delete("del_key") is True
        assert await tmp_storage.retrieve("del_key") is None

    async def test_delete_nonexistent(self, tmp_storage):
        assert await tmp_storage.delete("ghost_key") is False

    async def test_overwrite(self, tmp_storage):
        await tmp_storage.store("key", {"v": 1})
        await tmp_storage.store("key", {"v": 2})
        assert (await tmp_storage.retrieve("key"))["v"] == 2

    async def test_store_returns_json_path(self, tmp_storage):
        location = await tmp_storage.store("pathtest", {"x": 1})
        assert isinstance(location, str)
        assert location.endswith(".json")

    async def test_list_keys_rejects_traversal(self, tmp_storage):
        for prefix in ("..", "../other", "/etc"):
            with pytest.raises(ValueError):
                await tmp_storage.list_keys(prefix=prefix)

    async def test_failed_write_keeps_previous_value(self, tmp_storage, tmp_path):
        await tmp_storage.store("key", {"v": 1})

        def torn_write(self, body):
            with open(self, "wb") as f:
                f.write(body[:3])
            raise OSError("disk full")

        with patch.object(Path, "write_bytes", torn_write), pytest.raises(OSError):
            await tmp_storage.store("key", {"v": 2})
        assert await tmp_storage.retrieve("key") == {"v": 1}
        assert [p.name for p in tmp_path.iterdir()] == ["key.json"]


class FakeS3:
    def __init__(self, keys):
        self.keys = keys
        self.read_thread = None

    def list_objects_v2(self, *, Prefix, ContinuationToken="0", **kw):  # noqa: N803
        found = [k for k in self.keys if k.startswith(Prefix)]
        start = int(ContinuationToken)
        page = {"Contents": [{"Key": k} for k in found[start : start + 2]], "IsTruncated": start + 2 < len(found)}
        return {**page, "NextContinuationToken": str(start + 2)}

    def get_object(self, **kw):
        fake = self

        class Body:
            def read(self):
                fake.read_thread = threading.current_thread()
                return b'{"a": 1}'

        return {"Body": Body()}


class TestS3Storage:
    def _storage(self, keys=()):
        storage = S3Storage()
        storage._prefix = "pawgrab"
        storage._client = FakeS3(list(keys))
        return storage

    async def test_list_pages_through_and_stays_in_prefix(self):
        keys = [f"pawgrab/crawl/k{i}.json" for i in range(5)] + ["pawgrab/crawl_archive/old.json"]
        assert await self._storage(keys).list_keys("crawl") == [f"k{i}" for i in range(5)]

    async def test_body_is_read_off_the_event_loop(self):
        storage = self._storage()
        assert await storage.retrieve("k") == {"a": 1}
        assert storage._client.read_thread is not threading.main_thread()

    async def test_key_cannot_reach_another_prefix(self):
        with pytest.raises(ValueError):
            await self._storage().store("../secrets/x", {}, prefix="crawl")


class TestPersistResult:
    async def test_disabled_when_no_backend(self):
        with patch("pawgrab.engine.storage.settings") as mock_settings:
            mock_settings.storage_backend = ""
            assert await persist_result("scrape", "job123", {"data": "x"}) is None

    async def test_uses_filesystem_backend(self, tmp_path):
        storage_mod._storage = None
        with patch("pawgrab.engine.storage.settings") as mock_settings:
            mock_settings.storage_backend = "filesystem"
            mock_settings.storage_path = str(tmp_path)
            result = await persist_result("scrape", "job456", {"result": "ok"})
        assert result is not None
        storage_mod._storage = None

    async def test_handles_exception_gracefully(self):
        storage_mod._storage = None
        with patch("pawgrab.engine.storage.settings") as mock_settings:
            mock_settings.storage_backend = "filesystem"
            mock_settings.storage_path = "/nonexistent/readonly/path/that/fails"
            await persist_result("scrape", "job789", {"data": "x"})
        storage_mod._storage = None


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """Turn filesystem storage on and return a function that reads what was saved."""
    import orjson

    from pawgrab.engine import storage

    monkeypatch.setattr(storage.settings, "storage_backend", "filesystem")
    monkeypatch.setattr(storage.settings, "storage_path", str(tmp_path))
    monkeypatch.setattr(storage, "_storage", None)

    async def read():
        await storage.drain()
        return {str(p.relative_to(tmp_path)): orjson.loads(p.read_bytes()) for p in tmp_path.rglob("*.json")}

    return read


async def _scrape(**kwargs):
    url = kwargs.pop("url", "https://a.com/")
    html = kwargs.pop("html", "<html><body><article><p>" + "ordinary words to read here " * 60 + "</p></article></body></html>")
    with (
        patch("pawgrab.engine.scrape_service.guard_url", AsyncMock()),
        patch("pawgrab.engine.scrape_service.fetch_page", AsyncMock(return_value=FetchResult(html, kwargs.pop("status", 200), url))),
    ):
        return await scrape_url(url, cache_ttl=0, **kwargs)


async def test_scrapes_are_saved(saved):
    await _scrape()
    ((path, body),) = (await saved()).items()
    assert path.startswith("scrape/") and "ordinary words" in body["markdown"]


@pytest.mark.parametrize(
    "personal",
    [
        {"cookies": {"sid": "1"}},
        {"headers": {"Authorization": "Bearer x"}},
        {"headers": {"X-Api-Key": "x"}},
        {"url": "https://user:pw@a.com/"},
        {"actions": [object()]},
    ],
)
async def test_personal_scrapes_are_not_saved(saved, personal):
    assert (await _scrape(**personal)).success
    assert await saved() == {}


async def test_session_scrapes_are_not_saved(saved, fake_redis):
    with patch("pawgrab.engine.sessions.get_session", AsyncMock(return_value={"own_cookies": {}, "site_cookies": {}, "headers": {}})):
        assert (await _scrape(session_id="abc")).success
    assert await saved() == {}


async def test_failed_scrapes_are_not_saved(saved):
    assert not (await _scrape(html="", status=500)).success
    assert await saved() == {}


async def test_slow_storage_does_not_hold_the_scrape(saved, monkeypatch):
    from pawgrab.engine import storage

    release = asyncio.Event()

    class Slow(storage.StorageBackend):
        async def store(self, key, data, *, prefix=""):
            await release.wait()

    monkeypatch.setattr(storage, "_storage", Slow())
    monkeypatch.setattr(storage, "_MAX_PENDING", 2)
    for _ in range(4):
        await asyncio.wait_for(_scrape(), 5)
    assert len(storage._pending) == 2
    release.set()
    await storage.drain()
    assert not storage._pending
