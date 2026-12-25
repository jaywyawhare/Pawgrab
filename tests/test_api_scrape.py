from pawgrab import __version__


async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code in (200, 503)
    data = resp.json()

    assert data["status"] in ("ok", "degraded", "unhealthy")
    assert data["checks"]["api"] == "ok"


async def test_status(client):
    resp = await client.get("/status")
    data = resp.json()
    assert data["service"] == "pawgrab"
    assert data["version"] == __version__


async def test_scrape_missing_url(client):
    resp = await client.post("/scrape", json={})
    assert resp.status_code == 422


async def test_scrape_invalid_url(client):
    resp = await client.post("/scrape", json={"url": "not-a-url"})
    assert resp.status_code == 422


async def test_validation_errors_match_the_published_schema(client):
    spec = (await client.get("/openapi.json")).json()
    error = {"$ref": "#/components/schemas/ErrorResponse"}
    for path in ("/scrape", "/crawl", "/monitors", "/browser/sessions"):
        assert spec["paths"][path]["post"]["responses"]["422"]["content"]["application/json"]["schema"] == error
    resp = await client.post("/scrape", json={"url": "nope"})
    assert resp.json().keys() == spec["components"]["schemas"]["ErrorResponse"]["properties"].keys()
