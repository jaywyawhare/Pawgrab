from unittest.mock import AsyncMock, patch


async def test_map_missing_url(client):
    resp = await client.post("/map", json={})
    assert resp.status_code == 422


async def test_map_success(client):
    with patch("pawgrab.api.map.discover_urls", new_callable=AsyncMock) as mock_discover:
        mock_discover.return_value = (
            ["https://example.com/page1", "https://example.com/page2"],
            "sitemap",
        )
        resp = await client.post("/map", json={"url": "https://example.com"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["total"] == 2
    assert data["source"] == "sitemap"
    assert len(data["urls"]) == 2


async def test_map_crawl_fallback(client):
    with patch("pawgrab.api.map.discover_urls", new_callable=AsyncMock) as mock_discover:
        mock_discover.return_value = (["https://example.com/about"], "crawl")
        resp = await client.post("/map", json={"url": "https://example.com"})

    data = resp.json()
    assert data["source"] == "crawl"


async def test_map_error_handling(client):
    with patch("pawgrab.api.map.discover_urls", new_callable=AsyncMock) as mock_discover:
        mock_discover.side_effect = Exception("connection failed")
        resp = await client.post("/map", json={"url": "https://example.com"})
    assert resp.status_code == 502


async def test_map_search_ranks_every_url_not_just_the_first_ones(client):
    urls = [f"https://example.com/page{i}" for i in range(50)] + ["https://example.com/pricing"]

    async def discover(url, *, include_subdomains, limit):
        return urls[:limit], "sitemap"

    with patch("pawgrab.api.map.discover_urls", discover):
        resp = await client.post("/map", json={"url": "https://example.com", "limit": 3, "search": "pricing"})
    assert resp.json()["urls"][0] == "https://example.com/pricing"
    assert resp.json()["total"] == 3


async def test_map_private_target_is_a_400(client):
    resp = await client.post("/map", json={"url": "http://127.0.0.1/"})
    assert (resp.status_code, resp.json()["code"]) == (400, "validation_error")
