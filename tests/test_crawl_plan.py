from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.ai.output import LLMNotConfiguredError, strict_compatible
from pawgrab.config import settings
from pawgrab.engine import crawl_plan


@pytest.fixture
def llm(monkeypatch):
    provider = AsyncMock()
    monkeypatch.setattr(crawl_plan, "get_provider", lambda: provider)
    monkeypatch.setattr(crawl_plan, "discover_urls", AsyncMock(return_value=(["https://a.com/blog/one", "https://a.com/shop/two"], "sitemap")))
    return provider


async def test_plan_shows_the_llm_real_urls_and_keeps_only_valid_settings(llm):
    llm.extract.return_value = {
        "include_path_patterns": ["^/blog/"],
        "exclude_path_patterns": ["(unclosed"],
        "max_pages": 1_000_000,
        "max_depth": 2,
        "sitemap": None,
        "strategy": "sideways",
        "allowed_domains": ["evil.test"],
        "ignore_query_parameters": False,
    }
    plan = await crawl_plan.plan_crawl("https://a.com/", "all {blog} posts")
    assert plan.model_dump(exclude_none=True) == {"include_path_patterns": ["^/blog/"], "max_pages": 10_000, "max_depth": 2}
    content, task = llm.extract.await_args.args
    assert "https://a.com/blog/one" in content and "all {blog} posts" in task


async def test_plan_works_when_the_site_cannot_be_sampled(llm, monkeypatch):
    monkeypatch.setattr(crawl_plan, "discover_urls", AsyncMock(side_effect=ConnectionError("down")))
    llm.extract.return_value = {"max_pages": 3}
    assert (await crawl_plan.plan_crawl("https://a.com/", "three pages")).max_pages == 3


def test_schema_fits_strict_mode():
    assert strict_compatible(crawl_plan._SCHEMA)


async def test_preview_and_its_failures(client, llm):
    llm.extract.return_value = {"include_path_patterns": ["^/blog/"]}
    body = {"url": "https://a.com", "prompt": "the blog"}
    assert (await client.post("/crawl/preview", json=body)).json()["settings"]["include_path_patterns"] == ["^/blog/"]
    llm.extract.side_effect = LLMNotConfiguredError("no key")
    resp = await client.post("/crawl/preview", json=body)
    assert (resp.status_code, resp.json()["code"]) == (503, "llm_unavailable")
    llm.extract.side_effect = RuntimeError("boom")
    assert (await client.post("/crawl", json=body)).status_code == 502
    with patch.object(crawl_plan, "get_provider") as provider:
        resp = await client.post("/crawl/preview", json={**body, "url": "http://127.0.0.1/"})
        provider.assert_not_called()
    assert resp.status_code == 400


def test_numbers_written_as_text_stay_within_the_server_cap():
    chosen = crawl_plan._usable_settings({"max_pages": "999999", "max_depth": 50, "delay": "nan"})
    assert (chosen.max_pages, chosen.max_depth, chosen.delay) == (settings.crawl_max_pages, 10, None)
