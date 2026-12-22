import hashlib
import hmac
from unittest.mock import AsyncMock, MagicMock, patch

from pawgrab.config import settings
from pawgrab.engine.webhook import send_webhook


async def test_webhook_success():
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        session_instance = AsyncMock()
        session_instance.post = AsyncMock(return_value=mock_resp)
        mock_session.return_value.__aenter__ = AsyncMock(return_value=session_instance)
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await send_webhook(
            "https://webhook.example.com/hook",
            job_id="abc123def456",
            job_type="crawl",
            status="completed",
            pages_scraped=10,
        )

    import orjson

    assert result is True
    session_instance.post.assert_called_once()
    call_kwargs = session_instance.post.call_args
    payload = orjson.loads(call_kwargs.kwargs["data"])
    assert payload["job_id"] == "abc123def456"
    assert payload["job_type"] == "crawl"
    assert payload["status"] == "completed"
    assert payload["pages_scraped"] == 10


async def test_webhook_failure_returns_false():
    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        session_instance = AsyncMock()
        session_instance.post = AsyncMock(side_effect=ConnectionError("refused"))
        mock_session.return_value.__aenter__ = AsyncMock(return_value=session_instance)
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await send_webhook(
            "https://webhook.example.com/hook",
            job_id="abc123",
            job_type="crawl",
            status="failed",
            error="timeout",
        )

    assert result is False


async def test_webhook_non_2xx_returns_false():
    mock_resp = MagicMock()
    mock_resp.status_code = 500

    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        session_instance = AsyncMock()
        session_instance.post = AsyncMock(return_value=mock_resp)
        mock_session.return_value.__aenter__ = AsyncMock(return_value=session_instance)
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

        result = await send_webhook(
            "https://webhook.example.com/hook",
            job_id="abc123",
            job_type="batch",
            status="completed",
        )

    assert result is False


async def test_webhook_payload_shape():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    captured_payload = {}

    async def capture_post(url, **kwargs):
        import orjson

        captured_payload.update(orjson.loads(kwargs["data"]))
        return mock_resp

    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        session_instance = AsyncMock()
        session_instance.post = capture_post
        mock_session.return_value.__aenter__ = AsyncMock(return_value=session_instance)
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

        await send_webhook(
            "https://hook.test",
            job_id="j1",
            job_type="crawl",
            status="completed",
            pages_scraped=5,
            total_pages=10,
            error=None,
        )

    assert set(captured_payload.keys()) == {
        "job_id",
        "job_type",
        "status",
        "pages_scraped",
        "total_pages",
        "error",
    }


async def test_webhook_hmac_signature(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "s3cr3t")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    captured = {}

    async def capture_post(url, **kwargs):
        captured["data"] = kwargs["data"]
        captured["headers"] = kwargs["headers"]
        return mock_resp

    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        session_instance = AsyncMock()
        session_instance.post = capture_post
        mock_session.return_value.__aenter__ = AsyncMock(return_value=session_instance)
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)
        await send_webhook("https://hook.test", job_id="j", job_type="crawl", status="completed")

    sig = captured["headers"]["X-Pawgrab-Signature"]
    expected = "sha256=" + hmac.new(b"s3cr3t", captured["data"], hashlib.sha256).hexdigest()
    assert sig == expected


async def test_webhook_blocks_ssrf():
    result = await send_webhook("http://169.254.169.254/", job_id="j", job_type="crawl", status="completed")
    assert result is False


async def _deliver(url, *statuses, primary_ip="93.184.216.34"):
    """Send a webhook against scripted statuses; returns (result, post mock)."""
    post = AsyncMock(side_effect=[MagicMock(status_code=s, primary_ip=primary_ip) for s in statuses])
    with patch("pawgrab.engine.webhook.AsyncSession") as mock_session:
        mock_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock(post=post))
        mock_session.return_value.__aexit__ = AsyncMock(return_value=False)
        return await send_webhook(url, job_id="j", job_type="crawl", status="completed"), post


async def test_webhook_does_not_follow_redirects():
    result, post = await _deliver("https://hook.test", 302)
    assert result is False
    assert post.await_args.kwargs["allow_redirects"] is False


async def test_webhook_refuses_rebound_private_peer():
    result, _ = await _deliver("https://hook.test", 200, primary_ip="10.0.0.5")
    assert result is False


async def test_webhook_retries_only_what_can_recover():
    result, post = await _deliver("https://hook.test", 503, 429, 200)
    assert result is True and post.await_count == 3
    result, post = await _deliver("https://hook.test", 404)
    assert result is False and post.await_count == 1


async def test_webhook_url_secret_is_not_logged():
    with patch("pawgrab.engine.webhook.logger") as log:
        await _deliver("https://hooks.test/services/T0/SECRET", 200)
        await _deliver("https://hooks.test/services/T0/SECRET", 404)
    assert log.mock_calls
    assert "SECRET" not in str(log.mock_calls)


async def test_webhook_signs_a_timestamp_for_each_attempt(monkeypatch):
    """The body signature alone lets a captured delivery be replayed for ever."""

    monkeypatch.setattr(settings, "webhook_secret", "s3cr3t")
    monkeypatch.setattr("pawgrab.engine.webhook.time", MagicMock(time=MagicMock(side_effect=[1000.9, 1003.0])))
    result, post = await _deliver("https://hook.test", 503, 200)
    assert result is True
    sent = [(c.kwargs["headers"], c.kwargs["data"]) for c in post.await_args_list]
    assert [h["X-Pawgrab-Timestamp"] for h, _ in sent] == ["1000", "1003"]
    for headers, body in sent:
        signed = headers["X-Pawgrab-Timestamp"].encode() + b"." + body
        assert headers["X-Pawgrab-Signature-V2"] == "sha256=" + hmac.new(b"s3cr3t", signed, hashlib.sha256).hexdigest()


async def test_unsigned_webhook_has_no_signature_headers():
    _, post = await _deliver("https://hook.test", 200)
    assert not any(name.startswith("X-Pawgrab") for name in post.await_args.kwargs["headers"])
