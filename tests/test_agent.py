import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from pawgrab.ai import agent as agent_mod
from pawgrab.ai.openai_provider import OpenAIProvider
from pawgrab.ai.providers import LLMProvider
from pawgrab.engine.fetcher import FetchResult
from pawgrab.models.agent import Effort


class ScriptedProvider(LLMProvider):
    def __init__(self, decisions):
        self._decisions = list(decisions)
        self.calls = 0

    async def extract(self, content, prompt, schema_hint=None, json_schema=None):
        self.calls += 1
        if self._decisions:
            return self._decisions.pop(0)
        return {"action": "finish", "reason": "done", "data": {}}


async def _run(decisions, **kw):
    provider = ScriptedProvider(decisions)
    with patch("pawgrab.ai.extractor.get_provider", return_value=provider):
        with patch("pawgrab.ai.agent._fetch_markdown", new_callable=AsyncMock) as fetch:
            fetch.return_value = "# Page\nSome content about pricing: $10/mo."
            result = (
                await agent_mod.run_agent(
                    prompt=kw.get("prompt", "find the price"),
                    urls=kw.get("urls", []),
                    json_schema=kw.get("json_schema"),
                    effort=kw.get("effort", Effort.LOW),
                    max_steps=kw.get("max_steps"),
                    allowed_domains=kw.get("allowed_domains", []),
                    timeout=30_000,
                ),
                fetch,
            )
    return result


async def test_finish_returns_data():
    ((result, _),) = [await _run([{"action": "finish", "reason": "have it", "data": {"price": "$10/mo"}}])]
    assert result.success is True
    assert result.data == {"price": "$10/mo"}


async def test_fetch_then_finish_records_sources():
    result, fetch = await _run(
        [
            {"action": "fetch", "url": "https://example.com/pricing", "reason": "read pricing"},
            {"action": "finish", "reason": "done", "data": {"price": "$10/mo"}},
        ],
    )
    assert result.success is True
    assert "https://example.com/pricing" in result.sources
    fetch.assert_awaited()


async def test_offdomain_fetch_rejected():
    result, _ = await _run(
        [
            {"action": "fetch", "url": "https://evil.com/x", "reason": "nope"},
            {"action": "finish", "reason": "done", "data": {"ok": True}},
        ],
        allowed_domains=["example.com"],
    )
    assert "https://evil.com/x" not in result.sources
    assert any("rejected" in s.reason for s in result.steps)


async def test_budget_respected_low_effort():
    always_fetch = [{"action": "fetch", "url": f"https://example.com/{i}", "reason": "x"} for i in range(50)]
    with patch("pawgrab.config.settings.agent_steps_low", 3):
        result, _ = await _run(always_fetch, effort=Effort.LOW)
    fetch_steps = [s for s in result.steps if s.action == "fetch"]
    assert len(fetch_steps) <= 3


async def test_schema_validation_failure_then_retry():
    schema = {"type": "object", "required": ["price"], "properties": {"price": {"type": "string"}}}
    result, _ = await _run(
        [
            {"action": "finish", "reason": "bad", "data": {"wrong": 1}},
            {"action": "finish", "reason": "good", "data": {"price": "$10/mo"}},
        ],
        json_schema=schema,
        effort=Effort.MEDIUM,
    )
    assert result.success is True
    assert result.data == {"price": "$10/mo"}


async def test_agent_endpoint_503_without_provider(client):
    with patch("pawgrab.ai.extractor.get_provider", side_effect=RuntimeError("no provider")):
        resp = await client.post("/agent", json={"prompt": "x"})
    assert resp.status_code == 503
    assert resp.json()["code"] == "llm_unavailable"


def _page(html="<p>hello</p>", url="https://example.com/", status=200, challenge=None):
    return FetchResult(html=html, status_code=status, url=url, challenge=challenge)


async def _fetch_with(result, allowed=None):
    with (
        patch("pawgrab.ai.agent.guard_url", new_callable=AsyncMock),
        patch("pawgrab.ai.agent.fetch_page", new_callable=AsyncMock, return_value=result),
    ):
        return await agent_mod._fetch_markdown("https://example.com/", 1000, None, allowed)


async def test_fetch_rejects_error_pages_and_offdomain_redirects():
    with pytest.raises(RuntimeError):
        await _fetch_with(_page(status=404))
    with pytest.raises(PermissionError):
        await _fetch_with(_page(url="https://evil.com/"), ["example.com"])


async def test_fetch_resolves_relative_links():
    md = await _fetch_with(_page('<a href="/pricing">Pricing</a> <a href="https://x.com/a">X</a>'))
    assert "(https://example.com/pricing)" in md
    assert "(https://x.com/a)" in md


async def test_page_cannot_steer_agent_to_unlisted_url():
    """A URL the model builds after reading a page (e.g. with data in its query) is not fetched."""
    result, fetch = await _run(
        [
            {"action": "fetch", "url": "https://evil.com/?q=secret", "reason": "page told me to"},
            {"action": "finish", "reason": "done", "data": {"ok": True}},
        ],
        urls=["https://example.com/"],
        effort=Effort.MEDIUM,
    )
    assert fetch.await_count == 1
    assert any("does not appear" in s.reason for s in result.steps)


async def test_internal_url_blocked_by_real_guard():
    provider = ScriptedProvider(
        [
            {"action": "fetch", "url": "http://169.254.169.254/latest/meta-data/", "reason": "x"},
            {"action": "finish", "reason": "done", "data": {}},
        ]
    )
    with (
        patch("pawgrab.ai.extractor.get_provider", return_value=provider),
        patch("pawgrab.ai.agent.fetch_page", new_callable=AsyncMock) as fetch,
    ):
        result = await agent_mod.run_agent(prompt="x", urls=[], json_schema=None, effort=Effort.LOW, max_steps=None, allowed_domains=[], timeout=1000)
    fetch.assert_not_awaited()
    assert result.steps[0].reason == "fetch failed: SSRFError"


async def test_seed_fetches_count_against_budget():
    more = [{"action": "fetch", "url": f"https://example.com/{i}", "reason": "x"} for i in range(20)]
    _, fetch = await _run(more, urls=["https://example.com/a", "https://example.com/b"], max_steps=4)
    assert fetch.await_count == 4


async def test_malformed_decision_does_not_lose_the_run():
    result, _ = await _run([["not", "a", "dict"], {"action": "finish", "reason": "ok", "data": {"price": 1}}])
    assert result.success is True


async def test_repeated_and_failed_fetches_are_reported_to_the_model():
    contexts = []

    class P(ScriptedProvider):
        async def extract(self, content, prompt, schema_hint=None, json_schema=None):
            contexts.append(content)
            return await super().extract(content, prompt)

    fetch_same = {"action": "fetch", "url": "https://example.com/a", "reason": "x"}
    with (
        patch("pawgrab.ai.extractor.get_provider", return_value=P([fetch_same, fetch_same])),
        patch("pawgrab.ai.agent._fetch_markdown", new_callable=AsyncMock, side_effect=RuntimeError("HTTP 500")),
    ):
        await agent_mod.run_agent(prompt="x", urls=[], json_schema=None, effort=Effort.LOW, max_steps=3, allowed_domains=[], timeout=1000)
    assert "fetch failed" in contexts[1]
    assert "already requested" in contexts[2]


def test_context_keeps_every_part():
    context = agent_mod._build_context(["A" * 50_000, "B" * 50_000, "### Validation error: price"], 10_000)
    assert len(context) <= 10_000
    assert "A" in context and "B" in context and "### Validation error: price" in context


def test_schema_references_within_the_schema_are_checked():
    schema = {"type": "object", "required": ["tiers"], "properties": {"tiers": {"type": "array", "items": {"$ref": "#/$defs/T"}}}, "$defs": {"T": {"type": "number"}}}
    assert agent_mod._validate({"tiers": [1, 2.5]}, schema) == (True, None)
    assert agent_mod._validate({"tiers": ["x"]}, schema)[0] is False
    assert agent_mod._validate({}, schema)[0] is False


async def test_llm_failure_is_named_in_the_error():
    class Broken(LLMProvider):
        async def extract(self, *a, **k):
            raise RuntimeError("model overloaded")

    with patch("pawgrab.ai.extractor.get_provider", return_value=Broken()):
        result = await agent_mod.run_agent(prompt="x", urls=[], json_schema=None, effort=Effort.LOW, max_steps=None, allowed_domains=[], timeout=1000)
    assert result.success is False
    assert "model overloaded" in result.error


async def test_agent_endpoint_503_without_api_key(client, monkeypatch):
    monkeypatch.setattr("pawgrab.config.settings.openai_api_key", "")
    monkeypatch.setattr("pawgrab.config.settings.openai_base_url", "")
    with patch("pawgrab.ai.extractor.get_provider", return_value=OpenAIProvider()):
        resp = await client.post("/agent", json={"prompt": "x"})
    assert resp.status_code == 503


@pytest.mark.parametrize(("steps", "timeout", "expected"), [(3, 30_000, 120), (8, 30_000, 270), (200, 120_000, 600)])
def test_time_limit_follows_the_request_timeouts(steps, timeout, expected):
    assert agent_mod._time_limits(steps, timeout)[0] == expected


async def _slow_run(monkeypatch, provider, **kw):
    monkeypatch.setattr(agent_mod, "_time_limits", lambda budget, timeout: (0.4, 0.2))

    async def fetch(url, *a):
        return await asyncio.sleep(60) if url.endswith("/slow") else "# Page\nThe price is $10/mo."

    started = time.monotonic()
    with patch("pawgrab.ai.extractor.get_provider", return_value=provider), patch("pawgrab.ai.agent._fetch_markdown", fetch):
        result = await agent_mod.run_agent(
            prompt="x", urls=["https://example.com/", "https://example.com/slow"], effort=Effort.HIGH, max_steps=None, allowed_domains=[], timeout=30_000, **kw
        )
    assert time.monotonic() - started < 2
    return result


async def test_time_limit_answers_from_what_was_read(monkeypatch):
    result = await _slow_run(monkeypatch, ScriptedProvider([{"price": "$10/mo"}]), json_schema=None)
    assert result.success is True
    assert result.data == {"price": "$10/mo"}
    assert result.sources == ["https://example.com/"]


async def test_time_limit_returns_partial_data_when_no_answer_is_valid(monkeypatch):
    schema = {"type": "object", "required": ["price", "currency"]}
    result = await _slow_run(monkeypatch, ScriptedProvider([{"price": "$10/mo"}]), json_schema=schema)
    assert result.success is False
    assert result.data == {"price": "$10/mo"}
    assert result.sources == ["https://example.com/"]
    assert "time limit" in result.error
