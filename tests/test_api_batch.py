from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.config import settings


def _queue(**pool):
    return patch.multiple(
        "pawgrab.api.batch",
        create_batch_job=AsyncMock(return_value="abcdef123456"),
        get_arq_pool=AsyncMock(**(pool or {"return_value": AsyncMock()})),
    )


@pytest.mark.parametrize(
    "body",
    [{}, {"urls": []}, {"urls": [f"https://example.com/{i}" for i in range(6)]}, {"urls": ["not-a-url"]}],
    ids=["missing_urls", "empty_urls", "too_many_urls", "invalid_url"],
)
async def test_batch_scrape_refuses_bad_input(client, body, monkeypatch):
    monkeypatch.setattr(settings, "batch_max_urls", 5)
    assert (await client.post("/batch/scrape", json=body)).status_code == 422


async def test_batch_scrape_creation(client):
    with _queue():
        resp = await client.post("/batch/scrape", json={"urls": ["https://example.com", "https://example.org"]})
    assert resp.status_code == 202
    data = resp.json()
    assert data["job_id"] == "abcdef123456"
    assert data["status"] == "queued"
    assert data["total_urls"] == 2


async def test_batch_status_invalid_job_id(client):
    resp = await client.get("/batch/invalid!")
    assert resp.status_code == 400


async def test_batch_status_not_found(client):
    with patch("pawgrab.api.batch.get_batch_job", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = None
        resp = await client.get("/batch/abcdef123456")
    assert resp.status_code == 404


async def test_batch_status_found(client):
    with patch("pawgrab.api.batch.get_batch_job", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = {
            "job_id": "abcdef123456",
            "status": "completed",
            "urls_scraped": 2,
            "total_urls": 2,
            "results": [],
            "error": None,
        }
        resp = await client.get("/batch/abcdef123456")

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "completed"
    assert data["urls_scraped"] == 2


async def test_batch_queue_unavailable(client):
    with _queue(side_effect=Exception("Redis down")):
        resp = await client.post("/batch/scrape", json={"urls": ["https://example.com"]})
    assert resp.status_code == 503
