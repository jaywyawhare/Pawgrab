from __future__ import annotations

from functools import reduce
from typing import Any

import orjson
import structlog

from pawgrab.ai import chunking
from pawgrab.ai.output import LLMNotConfiguredError
from pawgrab.ai.providers import get_llm_provider
from pawgrab.config import settings
from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.converter import html_to_markdown
from pawgrab.engine.fetcher import fetch_page
from pawgrab.utils.rate_limiter import guard_url

logger = structlog.get_logger()
_provider = None
_MIN_CHUNK_CHARS = 2_000


def get_provider():
    """The configured LLM provider, created once."""
    global _provider
    if _provider is None:
        _provider = get_llm_provider()
    return _provider


async def extract_from_url(
    url: str,
    prompt: str,
    schema_hint: dict[str, Any] | None = None,
    json_schema: dict[str, Any] | None = None,
    timeout: int = 30_000,
    browser_pool: object | None = None,
    chunk_strategy: str | None = None,
    chunk_size: int = 4000,
    chunk_overlap: int = 200,
) -> dict[str, Any]:
    """Fetch a page and extract structured data from its main content.
    @param chunk_strategy str - fixed, sliding or semantic, None to split only when too long
    """
    await guard_url(url)
    result = await fetch_page(url, timeout=timeout, browser_pool=browser_pool)
    if result.challenge and result.challenge.detected:
        raise RuntimeError(f"Blocked by the site's bot protection ({result.challenge.challenge_type}, HTTP {result.status_code})")
    cleaned = extract_content(result.html, url=result.url)
    markdown = html_to_markdown(cleaned.content_html)
    provider = get_provider()
    if chunk_strategy:
        return await _chunked_extract(
            markdown,
            prompt,
            provider,
            schema_hint=schema_hint,
            json_schema=json_schema,
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
    room = await provider.prompt_limit() - len(prompt) - len(orjson.dumps(json_schema or schema_hint or {}, default=str)) - 500
    if len(markdown) > room >= _MIN_CHUNK_CHARS:
        return await _extract_chunks(chunking.split_by_chars(markdown, room), prompt, provider, schema_hint=schema_hint, json_schema=json_schema)
    return await provider.extract(markdown, prompt, schema_hint, json_schema=json_schema)


async def _chunked_extract(
    markdown: str,
    prompt: str,
    provider,
    *,
    schema_hint: dict[str, Any] | None = None,
    json_schema: dict[str, Any] | None = None,
    chunk_strategy: str = "fixed",
    chunk_size: int = 4000,
    chunk_overlap: int = 200,
) -> dict[str, Any]:
    """Split the page with a chunking strategy and extract from each chunk."""
    chunks = chunking.get_chunker(chunk_strategy, chunk_size=chunk_size, overlap=chunk_overlap).chunk(markdown)
    if len(chunks) <= 1:
        return await provider.extract(markdown, prompt, schema_hint, json_schema=json_schema)

    if len(chunks) > settings.llm_max_chunks:
        chunks = chunking.pack_chunks(chunks, chunk_size)
    logger.info("chunked_extraction", num_chunks=len(chunks), strategy=chunk_strategy)
    return await _extract_chunks(chunks, prompt, provider, schema_hint=schema_hint, json_schema=json_schema)


async def _extract_chunks(
    chunks: list[str],
    prompt: str,
    provider,
    *,
    schema_hint: dict[str, Any] | None = None,
    json_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract from each chunk, up to PAWGRAB_LLM_MAX_CHUNKS of them, and merge the results."""
    max_chunks = settings.llm_max_chunks
    if len(chunks) > max_chunks:
        logger.warning("chunk_cap_applied", total_chunks=len(chunks), processed=max_chunks, dropped=len(chunks) - max_chunks)
        chunks = chunks[:max_chunks]
    results: list[dict[str, Any]] = []
    last_exc: Exception | None = None
    for i, chunk in enumerate(chunks):
        try:
            result = await provider.extract(chunk, prompt, schema_hint, json_schema=json_schema)
            results.append(result)
        except LLMNotConfiguredError:
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning("chunk_extraction_failed", chunk=i, error=str(exc))
    if not results:
        raise RuntimeError(f"Extraction failed for all {len(chunks)} chunks: {last_exc}") from last_exc
    return _merge_results(results)


async def enrich_scrape(
    markdown: str,
    *,
    summary: bool = False,
    question: str | None = None,
    highlights: bool = False,
) -> dict[str, Any]:
    """Generate the requested summary, answer and highlights in one LLM call."""
    if not markdown or not markdown.strip():
        return {}
    tasks: list[str] = []
    schema: dict[str, Any] = {"type": "object", "properties": {}}
    if summary:
        tasks.append("Summarize the page in 3-5 sentences.")
        schema["properties"]["summary"] = {"type": "string"}
    if question:
        tasks.append(f'Answer this question using only the page content: "{question}" If the page does not contain the answer, use null.')
        schema["properties"]["answer"] = {"type": ["string", "null"]}
    if highlights:
        tasks.append("Extract up to 8 key excerpts VERBATIM from the page (copy exact sentences, do not paraphrase).")
        schema["properties"]["highlights"] = {"type": "array", "items": {"type": "string"}}
    if not tasks:
        return {}
    provider = get_provider()
    result = await provider.extract(markdown, " ".join(tasks), schema_hint=schema)
    if not isinstance(result, dict):
        raise RuntimeError("LLM returned a list instead of the requested fields")
    out: dict[str, Any] = {}
    if summary and result.get("summary"):
        out["summary"] = str(result["summary"])
    if question and result.get("answer") not in (None, ""):
        out["answer"] = str(result["answer"])
    if highlights and result.get("highlights"):
        found = result["highlights"]
        out["highlights"] = [str(h) for h in (found if isinstance(found, list) else [found])][:8]
    return out


def _merge_results(results: list[Any]) -> Any:
    """Merge chunk results: lists and dicts combine, scalars keep the first non-empty value."""
    return reduce(_merge_value, results)


def _merge_value(old: Any, new: Any) -> Any:
    if old is None or old == "":
        return new if new is not None else old
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **{k: _merge_value(old.get(k), v) for k, v in new.items()}}
    if isinstance(old, list) and isinstance(new, list):
        seen = {_item_key(item) for item in old}
        return old + [item for item in new if _item_key(item) not in seen]
    return old


def _item_key(item: Any) -> bytes:
    return orjson.dumps(item, option=orjson.OPT_SORT_KEYS)
