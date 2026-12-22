import pytest


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        ({}, "prompt"),
        ({"strategy": "llm", "prompt": "  "}, "prompt"),
        ({"strategy": "css"}, "selectors"),
        ({"strategy": "xpath"}, "xpath_queries"),
        ({"strategy": "regex"}, "patterns"),
        ({"strategy": "table"}, "strategy"),
    ],
)
async def test_incomplete_batch_extract_is_rejected(client, body, missing):
    resp = await client.post("/batch/extract", json={"urls": ["https://example.com"], **body})
    assert resp.status_code == 422
    assert missing in resp.text
