import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pawgrab.ai import extractor as ext
from pawgrab.ai.extractor import _merge_results, enrich_scrape, extract_from_url
from pawgrab.ai.providers import LLMProvider
from pawgrab.config import settings
from pawgrab.engine.cleaner import CleanedContent
from pawgrab.engine.fetcher import FetchResult


class TestMergeResults:
    def test_single_result(self):
        assert _merge_results([{"name": "Alice", "age": 30}]) == {"name": "Alice", "age": 30}

    def test_list_values_concatenated_and_deduplicated(self):
        results = [{"items": ["a", "b"]}, {"items": ["b", "c"]}]
        merged = _merge_results(results)
        assert set(merged["items"]) == {"a", "b", "c"}
        assert merged["items"].count("b") == 1

    def test_scalar_first_non_null_wins(self):
        results = [{"title": None}, {"title": "Actual Title"}]
        assert _merge_results(results)["title"] == "Actual Title"
        results = [{"title": "First"}, {"title": "Second"}]
        assert _merge_results(results)["title"] == "First"

    def test_dict_values_merged(self):
        results = [
            {"meta": {"source": "web", "date": None}},
            {"meta": {"source": "other", "date": "2024-01-01"}},
        ]
        merged = _merge_results(results)["meta"]
        assert merged["source"] == "web"
        assert merged["date"] == "2024-01-01"

    def test_keys_from_multiple_results_combined(self):
        merged = _merge_results([{"a": 1}, {"b": 2}])
        assert merged["a"] == 1
        assert merged["b"] == 2

    def test_nested_lists_and_equal_looking_values_survive(self):
        merged = _merge_results([{"m": {"tags": ["a"]}, "ids": [1]}, {"m": {"tags": ["b"]}, "ids": ["1"]}])
        assert merged == {"m": {"tags": ["a", "b"]}, "ids": [1, "1"]}

    def test_repeats_within_one_chunk_are_kept(self):
        assert _merge_results([{"scores": [5, 5]}, {"scores": [5, 7, 7]}])["scores"] == [5, 5, 7, 7]

    def test_lists_of_records_merge(self):
        assert _merge_results([[{"a": 1}], [{"a": 1}, {"a": 2}]]) == [{"a": 1}, {"a": 2}]

    def test_empty_dict_result(self):
        assert _merge_results([{}]) == {}


class TestExtractFromUrl:
    async def test_basic_extraction_flow(self):
        mock_fetch_result = FetchResult(
            html="<html><body><p>Content</p></body></html>",
            status_code=200,
            url="https://example.com",
        )
        mock_cleaned = MagicMock(spec=CleanedContent)
        mock_cleaned.content_html = "<p>Content</p>"
        mock_provider = AsyncMock()
        mock_provider.prompt_limit = AsyncMock(return_value=100_000)
        mock_provider.extract = AsyncMock(return_value={"title": "Test"})
        with (
            patch("pawgrab.ai.extractor.guard_url", new_callable=AsyncMock),
            patch("pawgrab.ai.extractor.fetch_page", new_callable=AsyncMock, return_value=mock_fetch_result),
            patch("pawgrab.ai.extractor.extract_content", return_value=mock_cleaned),
            patch("pawgrab.ai.extractor.get_provider", return_value=mock_provider),
        ):
            result = await extract_from_url("https://example.com", prompt="Extract title")
        assert result == {"title": "Test"}
        mock_provider.extract.assert_called_once()

    async def test_robots_blocked_raises(self):
        with patch("pawgrab.ai.extractor.guard_url", new_callable=AsyncMock, side_effect=PermissionError("blocked")):
            with pytest.raises(PermissionError):
                await extract_from_url("https://example.com", prompt="test")

    async def test_chunked_extraction(self):
        mock_fetch_result = FetchResult(
            html="<html><body><p>Long content</p></body></html>",
            status_code=200,
            url="https://example.com",
        )
        mock_cleaned = MagicMock(spec=CleanedContent)
        mock_cleaned.content_html = "<p>" + "x " * 5000 + "</p>"
        mock_provider = AsyncMock()
        mock_provider.prompt_limit = AsyncMock(return_value=100_000)
        mock_provider.extract = AsyncMock(return_value={"data": "value"})
        with (
            patch("pawgrab.ai.extractor.guard_url", new_callable=AsyncMock),
            patch("pawgrab.ai.extractor.fetch_page", new_callable=AsyncMock, return_value=mock_fetch_result),
            patch("pawgrab.ai.extractor.extract_content", return_value=mock_cleaned),
            patch("pawgrab.ai.extractor.get_provider", return_value=mock_provider),
        ):
            result = await extract_from_url(
                "https://example.com",
                prompt="extract",
                chunk_strategy="fixed",
                chunk_size=100,
            )
        assert isinstance(result, dict)


async def test_chunk_cap_limits_llm_calls(monkeypatch):
    """A huge page must not fan out into unbounded LLM calls."""

    monkeypatch.setattr(settings, "llm_max_chunks", 3)

    class _Chunker:
        def chunk(self, md):
            return [f"chunk{i}" for i in range(50)]

    monkeypatch.setattr("pawgrab.ai.chunking.get_chunker", lambda *a, **k: _Chunker())
    provider = AsyncMock()
    provider.extract = AsyncMock(return_value={"x": 1})
    await ext._chunked_extract("x" * 10000, "prompt", provider, chunk_strategy="fixed", chunk_size=1)

    assert provider.extract.await_count == 3


async def test_all_chunks_failing_is_an_error():
    provider = AsyncMock()
    provider.extract = AsyncMock(side_effect=RuntimeError("quota exceeded"))
    with pytest.raises(RuntimeError, match="quota exceeded"):
        await ext._chunked_extract("One two three. " * 200, "p", provider, chunk_size=50)


async def test_many_short_sections_are_packed_before_the_cap(monkeypatch):
    monkeypatch.setattr("pawgrab.config.settings.llm_max_chunks", 5)
    markdown = "\n\n".join(f"# Section {i}\n\nBody of section number {i}." for i in range(60))
    provider = AsyncMock()
    provider.extract = AsyncMock(return_value={})
    await ext._chunked_extract(markdown, "p", provider, chunk_strategy="semantic", chunk_size=200)
    sent = "".join(c.args[0] for c in provider.extract.await_args_list)
    assert all(f"# Section {i}\n" in sent for i in range(60))


async def test_bot_wall_is_not_extracted_from():
    page = FetchResult(html="<p>Verify you are human</p>", status_code=403, url="https://example.com", challenge=MagicMock(detected=True, challenge_type="x"))
    provider = AsyncMock()
    with (
        patch("pawgrab.ai.extractor.guard_url", new_callable=AsyncMock),
        patch("pawgrab.ai.extractor.fetch_page", new_callable=AsyncMock, return_value=page),
        patch("pawgrab.ai.extractor.get_provider", return_value=provider),
        pytest.raises(RuntimeError, match="bot protection"),
    ):
        await extract_from_url("https://example.com", prompt="x")
    provider.extract.assert_not_called()


async def test_enrich_keeps_falsy_answers_and_string_highlights():
    provider = AsyncMock()
    provider.extract = AsyncMock(return_value={"answer": 0, "highlights": "One sentence."})
    with patch("pawgrab.ai.extractor.get_provider", return_value=provider):
        out = await enrich_scrape("text", question="how many?", highlights=True)
    assert out == {"answer": "0", "highlights": ["One sentence."]}


async def test_page_too_long_for_one_request_is_read_in_chunks(monkeypatch):
    seen = []

    class Provider(LLMProvider):
        max_prompt_chars = 5_000

        async def extract(self, content, prompt, schema_hint=None, json_schema=None):
            seen.append(content)
            return {"items": [int(n) for n in re.findall(r"Row number (\d+)", content)]}

    rows = "".join(f"<p>Row number {i} of a long page, with some more words in it.</p>" for i in range(400))
    page = FetchResult(html=f"<html><body><main>{rows}</main></body></html>", status_code=200, url="https://example.com")
    with (
        patch("pawgrab.ai.extractor.guard_url", new_callable=AsyncMock),
        patch("pawgrab.ai.extractor.fetch_page", new_callable=AsyncMock, return_value=page),
        patch("pawgrab.ai.extractor.get_provider", return_value=Provider()),
    ):
        assert (await extract_from_url("https://example.com", prompt="rows"))["items"] == list(range(400))
        assert max(map(len, seen)) <= 5_000
        seen.clear()
        monkeypatch.setattr("pawgrab.config.settings.llm_max_chunks", 2)
        await extract_from_url("https://example.com", prompt="rows")
    assert len(seen) == 2
