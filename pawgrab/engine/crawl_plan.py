from __future__ import annotations

import asyncio
import contextlib

import structlog
from pydantic import ValidationError

from pawgrab.ai.extractor import get_provider
from pawgrab.config import settings
from pawgrab.engine.sitemap import discover_urls
from pawgrab.models.crawl import CrawlSettings, CrawlStrategyType, SitemapMode
from pawgrab.utils.url_safety import SSRFError, assert_public_url

logger = structlog.get_logger()
_SAMPLE_URLS = 100
_SAMPLE_S = 10.0
_LLM_S = 90.0

_INSTRUCTIONS = """The content above lists some URLs of the website {url}. Turn the crawl request below into crawler settings.
- include_path_patterns: Python regular expressions searched in the URL path (not the host or query), such as "^/blog/". Only matching pages are followed. null for the whole site.
- exclude_path_patterns: the same, for pages to skip.
- max_pages: how many pages the request needs, at most {max_pages}. null if it does not say or imply a number.
- max_depth: link depth from the start page, 1 to 10. null if unclear.
- sitemap: "include" to also use the sitemap, "skip" to ignore it, "only" to crawl nothing else. null if the request does not care.
- ignore_query_parameters: true if URLs differing only in their query string are the same page for this request, else null.
- strategy: "bfs", "dfs", or "best_first" to visit pages about the keywords first. null if unclear.
- keywords: words for best_first, else null.
- delay: seconds between pages, only if the request asks for a slower crawl, else null.
Base patterns on the listed URLs where you can. Use null for everything the request leaves open.

Crawl request: {prompt}"""


def _nullable(**schema) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


_PROPERTIES = {
    "include_path_patterns": _nullable(type="array", items={"type": "string"}),
    "exclude_path_patterns": _nullable(type="array", items={"type": "string"}),
    "max_pages": _nullable(type="integer"),
    "max_depth": _nullable(type="integer"),
    "sitemap": _nullable(type="string", enum=[mode.value for mode in SitemapMode]),
    "ignore_query_parameters": _nullable(type="boolean"),
    "strategy": _nullable(type="string", enum=[strategy.value for strategy in CrawlStrategyType]),
    "keywords": _nullable(type="array", items={"type": "string"}),
    "delay": _nullable(type="number"),
}
_SCHEMA = {"type": "object", "properties": _PROPERTIES, "required": list(_PROPERTIES), "additionalProperties": False}


async def _sample_urls(url: str) -> list[str]:
    """Some of the site's URLs, or none if it is slow to answer."""
    try:
        async with asyncio.timeout(_SAMPLE_S):
            return (await discover_urls(url, limit=_SAMPLE_URLS))[0]
    except SSRFError:
        raise
    except Exception as exc:
        logger.info("crawl_plan_sample_failed", url=url, error=str(exc) or type(exc).__name__)
        return []


def _usable_settings(reply: dict) -> CrawlSettings:
    """The LLM's settings without empty or invalid ones."""
    fields = {name: value for name, value in reply.items() if name in CrawlSettings.model_fields and value not in (None, [], "", False)}
    for name, top in (("max_pages", settings.crawl_max_pages), ("max_depth", 10), ("delay", 60)):
        with contextlib.suppress(KeyError, TypeError, ValueError):
            fields[name] = min(float(fields[name]), top)
    try:
        return CrawlSettings(**fields)
    except ValidationError as exc:
        invalid = {error["loc"][0] for error in exc.errors()}
        logger.warning("crawl_plan_fields_dropped", fields=sorted(invalid))
        return CrawlSettings(**{name: value for name, value in fields.items() if name not in invalid})


async def plan_crawl(url: str, prompt: str) -> CrawlSettings:
    """Turn a plain-language description into crawl settings, using a sample of the site's URLs."""
    await assert_public_url(url)
    provider = get_provider()
    urls = await _sample_urls(url)
    task = _INSTRUCTIONS.format(url=url, max_pages=settings.crawl_max_pages, prompt=prompt)
    async with asyncio.timeout(_LLM_S):
        reply = await provider.extract("\n".join(urls), task, json_schema=_SCHEMA)
    return _usable_settings(reply if isinstance(reply, dict) else {})
