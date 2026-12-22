import json
import time

from pawgrab.engine.sessions import create_session, delete_session, get_session, merge_cookies_for_session, update_session


async def test_create_session_returns_16_char_id(mock_redis):
    session_id = await create_session()
    assert isinstance(session_id, str)
    assert len(session_id) == 16
    mock_redis.hset.assert_called_once()
    mock_redis.expire.assert_called_once()


async def test_create_session_custom_ttl(mock_redis):
    await create_session(ttl=7200)
    assert 7200 in mock_redis.expire.call_args.args


async def test_get_session_found(mock_redis):
    mock_redis.hgetall.return_value = {
        "session_id": "abc1234567890123",
        "cookies": '{"session": "tok123"}',
        "local_storage": "{}",
        "headers": '{"User-Agent": "test"}',
        "created_at": str(int(time.time())),
        "last_used": str(int(time.time())),
    }
    result = await get_session("abc1234567890123")
    assert result is not None
    assert result["session_id"] == "abc1234567890123"
    assert result["cookies"] == {"session": "tok123"}
    assert result["headers"] == {"User-Agent": "test"}


async def test_get_session_not_found(mock_redis):
    mock_redis.hgetall.return_value = {}
    assert await get_session("nonexistent") is None


async def test_update_session_success(mock_redis):
    mock_redis.eval.return_value = 1
    assert await update_session("sid123", cookies={"token": "abc"}, headers={"X-Auth": "key"}) is True
    mock_redis.eval.assert_called_once()


async def test_update_session_not_found(mock_redis):
    mock_redis.eval.return_value = 0
    assert await update_session("nonexistent", cookies={"x": "y"}) is False


async def test_delete_session(mock_redis):
    mock_redis.delete.return_value = 1
    assert await delete_session("sid123") is True
    mock_redis.delete.return_value = 0
    assert await delete_session("nonexistent") is False


async def test_merge_cookies_for_session(mock_redis):
    pipeline = mock_redis.pipeline.return_value
    pipeline.hget.return_value = '{"old": "value"}'
    await merge_cookies_for_session("sid123", {"new": "cookie"})
    pipeline.hset.assert_called_once()
    assert json.loads(pipeline.hset.call_args.args[2]) == {"old": "value", "new": "cookie"}


async def test_reading_an_expired_session_does_not_revive_it(mock_redis):
    mock_redis.hgetall.return_value = {"session_id": "s"}
    await get_session("s")
    mock_redis.hset.assert_not_called()
