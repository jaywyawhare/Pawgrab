import time
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.engine.scheduler import (
    _deserialize_schedule,
    _next_cron_time,
    create_schedule,
    delete_schedule,
    get_due_schedules,
    get_schedule,
    list_schedules,
    run_due_schedules,
    update_schedule_run,
    validate_cron,
)


class TestDeserializeSchedule:
    def _base_data(self, **overrides):
        data = {
            "schedule_id": "abc123",
            "url": "https://example.com",
            "cron": "0 * * * *",
            "max_pages": "10",
            "max_depth": "3",
            "formats": '["markdown"]',
            "webhook_url": "",
            "strategy": "bfs",
            "created_at": "1700000000",
            "last_run": "0",
            "next_run": "1700003600",
            "run_count": "5",
            "enabled": "1",
        }
        data.update(overrides)
        return data

    def test_basic_deserialization(self):
        result = _deserialize_schedule(self._base_data())
        assert result["schedule_id"] == "abc123"
        assert result["url"] == "https://example.com"
        assert result["max_pages"] == 10
        assert result["max_depth"] == 3
        assert result["formats"] == ["markdown"]
        assert result["run_count"] == 5
        assert result["enabled"] is True

    def test_disabled_schedule(self):
        result = _deserialize_schedule(self._base_data(enabled="0"))
        assert result["enabled"] is False

    def test_empty_webhook_url_becomes_none(self):
        result = _deserialize_schedule(self._base_data(webhook_url=""))
        assert result["webhook_url"] is None


class TestNextCronTime:
    def test_valid_cron_returns_future_timestamp(self):
        assert _next_cron_time("0 * * * *") > time.time()

    def test_invalid_cron_falls_back_to_1h(self):
        now = time.time()
        ts = _next_cron_time("not-a-cron")
        assert abs(ts - (now + 3600)) < 5


async def test_create_schedule(mock_redis):
    schedule_id = await create_schedule(
        url="https://example.com",
        cron="0 * * * *",
        max_pages=5,
        max_depth=2,
        formats=["markdown"],
    )
    assert isinstance(schedule_id, str)
    assert len(schedule_id) == 12
    mock_redis.hset.assert_called_once()
    mock_redis.sadd.assert_called_once()


async def test_get_schedule_found(mock_redis):
    mock_redis.hgetall.return_value = {
        "schedule_id": "abc123456789",
        "url": "https://example.com",
        "cron": "0 * * * *",
        "max_pages": "10",
        "max_depth": "3",
        "formats": '["markdown"]',
        "webhook_url": "",
        "strategy": "bfs",
        "created_at": "1700000000",
        "last_run": "0",
        "next_run": "1700003600",
        "run_count": "0",
        "enabled": "1",
    }
    result = await get_schedule("abc123456789")
    assert result is not None
    assert result["schedule_id"] == "abc123456789"


async def test_get_schedule_not_found(mock_redis):
    mock_redis.hgetall.return_value = {}
    assert await get_schedule("nonexistent") is None


async def test_list_schedules_empty(mock_redis):
    mock_redis.smembers.return_value = set()
    assert await list_schedules() == []


async def test_list_schedules_multiple(mock_redis):
    mock_redis.smembers.return_value = {"id1", "id2"}
    schedule_data = {
        "schedule_id": "id1",
        "url": "https://example.com",
        "cron": "0 * * * *",
        "max_pages": "10",
        "max_depth": "3",
        "formats": '["markdown"]',
        "webhook_url": "",
        "strategy": "bfs",
        "created_at": "1700000000",
        "last_run": "0",
        "next_run": "1700003600",
        "run_count": "0",
        "enabled": "1",
    }
    mock_redis.pipeline.return_value.execute = AsyncMock(return_value=[schedule_data, schedule_data])
    assert len(await list_schedules()) == 2


async def test_delete_schedule_success(mock_redis):
    mock_redis.delete.return_value = 1
    assert await delete_schedule("abc123") is True
    mock_redis.srem.assert_called_once()


async def test_delete_schedule_not_found(mock_redis):
    mock_redis.delete.return_value = 0
    assert await delete_schedule("nonexistent") is False


async def test_update_schedule_run(mock_redis):
    await update_schedule_run("abc123", "0 * * * *")
    mock_redis.hset.assert_called_once()
    mock_redis.hincrby.assert_called_once()


async def test_get_due_schedules():
    now = int(time.time())
    schedules = [
        {"enabled": True, "next_run": now - 10, "schedule_id": "due1"},
        {"enabled": True, "next_run": now + 3600, "schedule_id": "future"},
        {"enabled": False, "next_run": now - 10, "schedule_id": "disabled"},
    ]
    mock_redis = AsyncMock()
    mock_redis.set = AsyncMock(return_value=True)
    with (
        patch("pawgrab.engine.scheduler.list_schedules", new_callable=AsyncMock, return_value=schedules),
        patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, return_value=mock_redis),
    ):
        due = await get_due_schedules()
    assert len(due) == 1
    assert due[0]["schedule_id"] == "due1"

    mock_redis.set.assert_awaited_once()


async def test_get_due_schedules_skips_already_claimed():
    now = int(time.time())
    schedules = [{"enabled": True, "next_run": now - 10, "schedule_id": "due1"}]
    mock_redis = AsyncMock()
    mock_redis.set = AsyncMock(return_value=None)
    with (
        patch("pawgrab.engine.scheduler.list_schedules", new_callable=AsyncMock, return_value=schedules),
        patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, return_value=mock_redis),
    ):
        due = await get_due_schedules()
    assert due == []


async def test_create_schedule_rejects_invalid_cron():
    with pytest.raises(ValueError):
        await create_schedule(url="https://example.com", cron="not a cron")


def test_cron_that_never_fires_is_rejected():
    with pytest.raises(ValueError):
        validate_cron("0 0 30 2 *")
    validate_cron("0 0 29 2 *")


async def _make_due(redis, schedule_id):
    await redis.hset(f"pawgrab:schedule:{schedule_id}", "next_run", int(time.time()) - 100_000)


async def test_run_due_schedules_enqueues_once_and_moves_on(fake_redis):
    sid = await create_schedule(url="https://example.com", cron="0 * * * *", strategy="dfs", webhook_url="https://hook.test")
    pool = AsyncMock()
    assert await run_due_schedules(pool) == 0
    await _make_due(fake_redis, sid)
    assert await run_due_schedules(pool) == 1
    assert await run_due_schedules(pool) == 0
    schedule = await get_schedule(sid)
    assert schedule["run_count"] == 1 and schedule["next_run"] > time.time()
    args = pool.enqueue_job.await_args.args
    assert args == ("crawl_job", schedule["last_job_id"], "https://example.com", 10, 3, '["markdown"]', False, "dfs")


async def test_run_due_schedules_skips_while_previous_crawl_runs(fake_redis):
    sid = await create_schedule(url="https://example.com", cron="* * * * *")
    pool = AsyncMock()
    await _make_due(fake_redis, sid)
    await run_due_schedules(pool)
    await fake_redis.hset(f"pawgrab:schedule:{sid}", "next_run", 1)
    assert await run_due_schedules(pool) == 0
    schedule = await get_schedule(sid)
    assert schedule["run_count"] == 1 and schedule["next_run"] > 1


async def test_run_due_schedules_retries_after_enqueue_failure(fake_redis):
    sid = await create_schedule(url="https://example.com", cron="0 * * * *")
    await _make_due(fake_redis, sid)
    pool = AsyncMock()
    pool.enqueue_job.side_effect = [ConnectionError("down"), None]
    assert await run_due_schedules(pool) == 0
    assert await run_due_schedules(pool) == 1


async def test_update_does_not_resurrect_deleted_schedule(fake_redis):
    sid = await create_schedule(url="https://example.com", cron="0 * * * *")
    await delete_schedule(sid)
    await update_schedule_run(sid, "0 * * * *")
    assert await get_schedule(sid) is None
