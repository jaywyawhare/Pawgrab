from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.models.crawl import CrawlResponse, CrawlStatus


def _queue(**pool):
    return patch.multiple(
        "pawgrab.api.crawl",
        create_job=AsyncMock(return_value="abcdef123456"),
        get_arq_pool=AsyncMock(**(pool or {"return_value": AsyncMock()})),
    )


@pytest.mark.parametrize("body", [{}, {"url": "not-a-url"}], ids=["missing_url", "invalid_url"])
async def test_crawl_refuses_bad_input(client, body):
    assert (await client.post("/crawl", json=body)).status_code == 422


async def test_crawl_creates_job(client):
    with _queue():
        resp = await client.post("/crawl", json={"url": "https://example.com"})

    assert resp.status_code == 202
    data = resp.json()
    assert data["job_id"] == "abcdef123456"
    assert data["status"] == "queued"
    assert "example.com" in data["url"]


@pytest.mark.parametrize(
    "options",
    [
        {"max_pages": 50, "max_depth": 5, "strategy": "dfs"},
        {"allowed_domains": ["example.com"], "blocked_domains": ["ads.example.com"]},
    ],
    ids=["limits", "domain_filters"],
)
async def test_crawl_accepts_options(client, options):
    with _queue():
        resp = await client.post("/crawl", json={"url": "https://example.com", **options})
    assert resp.status_code == 202


async def test_crawl_queue_unavailable(client):
    with _queue(side_effect=Exception("Redis down")):
        resp = await client.post("/crawl", json={"url": "https://example.com"})

    assert resp.status_code == 503
    assert resp.json()["code"] == "queue_unavailable"


async def test_crawl_status_invalid_job_id(client):
    resp = await client.get("/crawl/not-valid!")
    assert resp.status_code == 400


async def test_crawl_status_not_found(client):
    with patch("pawgrab.api.crawl.get_job", new_callable=AsyncMock, return_value=None):
        resp = await client.get("/crawl/abcdef123456")

    assert resp.status_code == 404
    assert resp.json()["code"] == "resource_not_found"


async def test_crawl_status_found(client):
    job = CrawlResponse(
        job_id="abcdef123456",
        status=CrawlStatus.IN_PROGRESS,
        url="https://example.com",
        pages_scraped=5,
    )
    with patch("pawgrab.api.crawl.get_job", new_callable=AsyncMock, return_value=job):
        resp = await client.get("/crawl/abcdef123456")

    assert resp.status_code == 200
    data = resp.json()
    assert data["job_id"] == "abcdef123456"
    assert data["status"] == "in_progress"


async def test_invalid_path_pattern_is_refused_up_front(client):
    """The worker compiles these before its error handling starts, so a bad one left the job queued forever."""
    resp = await client.post("/crawl", json={"url": "https://example.com", "exclude_path_patterns": ["*admin"]})
    assert resp.status_code == 422
    assert "regular expression" in resp.json()["details"]
