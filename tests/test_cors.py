from pawgrab.config import settings
from tests.conftest import app_client


async def test_browser_pages_can_read_response_headers(monkeypatch):
    monkeypatch.setattr(settings, "cors_allow_origins", "https://app.example")
    async with app_client() as client:
        response = await client.get("/health", headers={"Origin": "https://app.example"})
    exposed = response.headers["access-control-expose-headers"]
    assert "X-Logo-Type" in exposed and "X-Request-ID" in exposed
