from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from pawgrab.ai.openai_provider import OpenAIProvider
from pawgrab.ai.output import LLMNotConfiguredError, LLMPermanentError, api_error, parse_reply
from pawgrab.ai.providers import (
    AnthropicProvider,
    GeminiProvider,
    LLMProvider,
    OllamaProvider,
    ResilientProvider,
    _token_ceiling,
    get_llm_provider,
)


class TestLLMProviderBase:
    async def test_base_extract_raises_not_implemented(self):
        with pytest.raises(NotImplementedError):
            await LLMProvider().extract("content", "prompt")


class TestGetLlmProvider:
    def test_returns_openai_by_default(self):
        with patch("pawgrab.ai.providers.settings") as mock_settings:
            mock_settings.llm_provider = "openai"
            mock_settings.llm_fallback_provider = ""
            mock_settings.llm_max_retries = 0
            with patch("pawgrab.ai.openai_provider.OpenAIProvider") as mock_cls:
                mock_cls.return_value = MagicMock()
                get_llm_provider()
        mock_cls.assert_called_once()

    @pytest.mark.parametrize(
        "name,provider",
        [("anthropic", AnthropicProvider), ("gemini", GeminiProvider), ("ollama", OllamaProvider)],
    )
    def test_returns_named_provider(self, name, provider):
        with patch("pawgrab.ai.providers.settings", llm_fallback_provider="", llm_max_retries=0, llm_max_output_tokens=4096):
            assert isinstance(get_llm_provider(name), provider)

    async def test_resilient_retries_then_falls_back(self):
        class _Failing:
            calls = 0

            async def extract(self, *a, **k):
                _Failing.calls += 1
                raise RuntimeError("primary down")

        class _Fallback:
            async def extract(self, *a, **k):
                return {"ok": True}

        rp = ResilientProvider(_Failing(), _Fallback(), max_retries=2)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await rp.extract("c", "p")
        assert result == {"ok": True}
        assert _Failing.calls == 3


class TestAnthropicProvider:
    def _provider(self, **create):
        provider = AnthropicProvider(api_key="test_key", model="claude-3")
        provider._client = AsyncMock()
        provider._client.messages.create = AsyncMock(**create)
        return provider

    @staticmethod
    def _reply(text):
        return MagicMock(content=[MagicMock(text=text)])

    async def test_extract_success(self):
        provider = self._provider(return_value=self._reply('{"title": "Test Page"}'))
        assert await provider.extract("content text", "extract title") == {"title": "Test Page"}

    async def test_invalid_json_raises(self):
        with pytest.raises(RuntimeError, match="invalid JSON"):
            await self._provider(return_value=self._reply("not valid json")).extract("content", "prompt")

    async def test_json_schema_reaches_the_model_and_is_enforced(self):
        provider = self._provider(return_value=self._reply('```json\n{"other": 1}\n```'))
        schema = {"type": "object", "properties": {"price": {"type": "string"}}, "required": ["price"]}
        with pytest.raises(RuntimeError, match="missing required"):
            await provider.extract("content", "prompt", json_schema=schema)
        sent = provider._client.messages.create.await_args.kwargs["messages"][0]["content"]
        assert '"required":["price"]' in sent

    async def test_api_error_raises(self):
        with pytest.raises(RuntimeError, match="Anthropic API error"):
            await self._provider(side_effect=RuntimeError("API error")).extract("content", "prompt")


class TestOllamaProvider:
    provider = OllamaProvider(base_url="http://localhost:11434", model="llama3")

    def _http(self, payload):
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.post.return_value = MagicMock(json=lambda: payload)
        return patch("curl_cffi.requests.AsyncSession", return_value=session)

    async def test_extract_success(self):
        with self._http({"message": {"content": '{"extracted": "data"}'}}):
            assert await self.provider.extract("content", "extract data") == {"extracted": "data"}

    async def test_api_error_raises(self):
        with patch("curl_cffi.requests.AsyncSession", side_effect=Exception("connection refused")):
            with pytest.raises(RuntimeError, match="Ollama API error"):
                await self.provider.extract("content", "prompt")

    @pytest.mark.parametrize("payload", [{"error": "model 'x' not found"}, {"message": {"content": ""}}, {"message": {"content": '{"a": '}, "done_reason": "length"}])
    async def test_failed_replies_are_not_empty_successes(self, payload):
        with self._http(payload), pytest.raises(RuntimeError):
            await self.provider.extract("content", "prompt")


class _StatusError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class TestOpenAIProvider:
    def _provider(self, *replies):
        provider = OpenAIProvider(api_key="k", model="m")
        provider._client = MagicMock()
        provider._client.chat.completions.create = AsyncMock(side_effect=list(replies))
        return provider, provider._client.chat.completions.create

    @staticmethod
    def _reply(content, finish="stop", refusal=None):
        return MagicMock(choices=[MagicMock(finish_reason=finish, message=MagicMock(content=content, refusal=refusal))])

    async def test_refusal_and_cutoff_are_permanent_errors(self):
        for reply in (self._reply(None, refusal="I can't"), self._reply('{"a": "b', finish="length"), self._reply("", finish="content_filter")):
            provider, _ = self._provider(reply)
            with pytest.raises(LLMPermanentError):
                await provider.extract("c", "p")

    async def test_no_choices_raises_runtime_error(self):
        provider, _ = self._provider(MagicMock(choices=[]))
        with pytest.raises(RuntimeError):
            await provider.extract("c", "p")

    async def test_strict_only_for_closed_schemas(self):
        open_schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        closed = {**open_schema, "required": ["a"], "additionalProperties": False}
        provider, create = self._provider(self._reply('{"a": "1"}'), self._reply('{"a": "1"}'))
        await provider.extract("c", "p", json_schema=open_schema)
        assert create.await_args.kwargs["response_format"]["json_schema"]["strict"] is False
        await provider.extract("c", "p", json_schema=closed)
        assert create.await_args.kwargs["response_format"]["json_schema"]["strict"] is True

    async def test_models_that_reject_max_tokens(self):
        from openai import BadRequestError

        response = httpx.Response(400, request=httpx.Request("POST", "http://x"))
        error = BadRequestError("Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.", response=response, body=None)
        provider, create = self._provider(error, self._reply('{"a": 1}'))
        assert await provider.extract("c", "p") == {"a": 1}
        assert "max_completion_tokens" in create.await_args.kwargs
        assert "max_tokens" not in create.await_args.kwargs

    def test_sdk_does_not_add_its_own_retries(self):
        assert OpenAIProvider(api_key="k")._get_client().max_retries == 0


class TestGeminiProvider:
    def _provider(self, finish, *parts):
        finish_reason = MagicMock()
        finish_reason.name = finish
        content = MagicMock(parts=[MagicMock(text=text, thought=thought) for text, thought in parts] or None)
        provider = GeminiProvider(api_key="k", model="m")
        provider._client = MagicMock()
        create = provider._client.aio.models.generate_content = AsyncMock(return_value=MagicMock(candidates=[MagicMock(finish_reason=finish_reason, content=content)]))
        return provider, create

    async def test_thoughts_are_not_part_of_the_answer(self):
        provider, create = self._provider("STOP", ("{thinking about it}", True), ('{"a": 1}', None))
        assert await provider.extract("c", "p") == {"a": 1}
        assert create.await_args.kwargs["config"]["response_mime_type"] == "application/json"

    def test_client_has_a_timeout_in_milliseconds(self):
        sdk = MagicMock()
        with patch("pawgrab.ai.providers._require", return_value=sdk) as require:
            GeminiProvider(api_key="k", model="m")._get_client()
        require.assert_called_once_with("google.genai", "gemini")
        assert sdk.Client.call_args.kwargs["http_options"]["timeout"] == 120_000

    async def test_blocked_reply_is_permanent(self):
        provider, _ = self._provider("SAFETY")
        with pytest.raises(LLMPermanentError):
            await provider.extract("c", "p")

    async def test_bad_request_is_permanent(self):
        class APIError(Exception):
            code = 400

        provider, create = self._provider("STOP")
        create.side_effect = APIError("bad request")
        with pytest.raises(LLMPermanentError):
            await provider.extract("c", "p")


class TestOllamaContext:
    def _provider(self, monkeypatch, context):
        sent = []

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json, timeout):
                if url.endswith("/api/show"):
                    return MagicMock(json=lambda: {"model_info": {"llama.context_length": context}} if context else {"error": "x"})
                sent.append(json)
                return MagicMock(json=lambda: {"message": {"content": '{"a": 1}'}})

        monkeypatch.setattr("curl_cffi.requests.AsyncSession", Session)
        return OllamaProvider(base_url="http://localhost:11434", model="m"), sent

    @pytest.mark.parametrize(
        ("content", "context", "expected"),
        [("word " * 100, 131_072, 8_192), ("word " * 4_000, 131_072, 16_384), ("word " * 9_000, 131_072, 32_768), ("word " * 9_000, 8_192, 8_192), ("word " * 9_000, None, 8_192)],
    )
    async def test_context_is_sized_from_the_prompt(self, monkeypatch, content, context, expected):
        provider, sent = self._provider(monkeypatch, context)
        await provider.extract(content, "extract the THING")
        assert sent[0]["options"]["num_ctx"] == expected

    @pytest.mark.parametrize("content", ["word " * 20_000, "1.5|" * 20_000, "漢字" * 20_000])
    async def test_page_is_trimmed_so_the_instructions_fit(self, monkeypatch, content):
        provider, sent = self._provider(monkeypatch, 8_192)
        await provider.extract(content, "extract the THING", json_schema={"type": "object", "properties": {"a": {}}})
        messages, options = sent[0]["messages"], sent[0]["options"]
        assert "extract the THING" in messages[1]["content"] and '"properties"' in messages[1]["content"]
        assert content[:500] in messages[1]["content"]
        assert sum(_token_ceiling(m["content"]) for m in messages) + options["num_predict"] <= options["num_ctx"]

    async def test_instructions_larger_than_the_context_are_refused(self, monkeypatch):
        provider, sent = self._provider(monkeypatch, 4_096)
        with pytest.raises(LLMPermanentError, match="4096-token"):
            await provider.extract("content", "word " * 20_000)
        assert sent == []


async def test_permanent_errors_are_not_retried():
    primary = AsyncMock()
    primary.extract = AsyncMock(side_effect=api_error("X", _StatusError("bad request", 400)))
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(RuntimeError, match="bad request"):
        await ResilientProvider(primary, None, max_retries=3).extract("c", "p")
    assert primary.extract.await_count == 1


async def test_unconfigured_fallback_does_not_hide_the_real_error():
    primary, fallback = AsyncMock(), AsyncMock()
    primary.extract = AsyncMock(side_effect=RuntimeError("primary overloaded"))
    fallback.extract = AsyncMock(side_effect=LLMNotConfiguredError("no key"))
    with pytest.raises(RuntimeError, match="primary overloaded"):
        await ResilientProvider(primary, fallback, max_retries=0).extract("c", "p")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [('{"a": 1}', {"a": 1}), ('```json\n{"a": 1}\n```', {"a": 1}), ('Here you go: {"a": 1}. Enjoy', {"a": 1}), ('[{"a": 1}]', [{"a": 1}])],
)
def test_parse_reply(raw, expected):
    assert parse_reply(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "null", "42", "sorry, no", "{broken"])
def test_parse_reply_rejects(raw):
    with pytest.raises(RuntimeError):
        parse_reply(raw)
