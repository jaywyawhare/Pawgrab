from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

import orjson
import structlog

from pawgrab.ai import extractor
from pawgrab.ai.output import LLMNotConfiguredError, schema_error
from pawgrab.config import settings
from pawgrab.engine import index, search_provider
from pawgrab.engine.converter import html_to_markdown
from pawgrab.engine.fetcher import fetch_page
from pawgrab.models.agent import AgentResponse, AgentStep, Effort
from pawgrab.utils.rate_limiter import guard_url
from pawgrab.utils.url_safety import redact_url_creds

logger = structlog.get_logger()

_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["fetch", "search", "finish"]},
        "url": {"type": ["string", "null"], "description": "URL to fetch (action=fetch)"},
        "query": {"type": ["string", "null"], "description": "Web search query (action=search)"},
        "reason": {"type": "string", "description": "One short sentence: why this step"},
        "data": {"type": ["object", "null"], "description": "Final extracted object (action=finish only)"},
    },
    "required": ["action", "reason"],
}


def _time_limits(budget: int, timeout: int) -> tuple[float, float]:
    """Seconds for the whole run, and the part kept back for a final answer."""
    total = min(max(timeout * (budget + 1), settings.max_timeout) / 1000, settings.worker_job_timeout)
    return total, min(total / 4, 60)


def _domain_ok(url: str, allowed: list[str]) -> bool:
    if not allowed:
        return True
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == d.lower().removeprefix("www.") or host.endswith(f".{d.lower().removeprefix('www.')}") for d in allowed)


_PAGE_CHARS = 12_000
_HOST_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b")


async def _fetch_markdown(url: str, timeout: int, browser_pool: object | None, allowed_domains: list[str] | None = None, proxy_pool: object | None = None) -> str:
    """Fetch a whole page as Markdown. Raises when it is blocked, an error, or off *allowed_domains*."""
    await guard_url(url)
    result = await fetch_page(url, timeout=timeout, browser_pool=browser_pool, proxy_pool=proxy_pool)
    final_url = result.url or url
    if not _domain_ok(final_url, allowed_domains or []):
        raise PermissionError("redirected off allowed_domains")
    if result.challenge and result.challenge.detected:
        raise RuntimeError("blocked by the site's bot protection")
    if result.status_code >= 400:
        raise RuntimeError(f"HTTP {result.status_code}")
    return await asyncio.to_thread(html_to_markdown, result.html, final_url)


def _build_context(parts: list[str], limit: int) -> str:
    """Join *parts*, trimming only the longest ones to fit *limit* characters."""
    if not parts:
        return "(no pages fetched yet)"
    room = max(limit - 2 * len(parts), 0)
    share: dict[int, int] = {}
    for done, i in enumerate(sorted(range(len(parts)), key=lambda i: len(parts[i]))):
        share[i] = min(len(parts[i]), room // (len(parts) - done))
        room -= share[i]
    return "\n\n".join(part[: share[i]] for i, part in enumerate(parts))


def _validate(data: Any, json_schema: dict | None) -> tuple[bool, str | None]:
    if not isinstance(data, dict):
        return False, "agent did not return an object"
    if not json_schema:
        return True, None
    error = schema_error(data, json_schema)
    return error is None, f"schema validation failed: {error}" if error else None


async def run_agent(
    *,
    prompt: str,
    urls: list[str],
    json_schema: dict | None,
    effort: Effort,
    max_steps: int | None,
    allowed_domains: list[str],
    timeout: int,
    browser_pool: object | None = None,
    proxy_pool: object | None = None,
) -> AgentResponse:
    """Run the bounded extraction agent and return its result."""
    provider = extractor.get_provider()
    prompt_limit = await provider.prompt_limit()
    budget = max_steps if max_steps is not None else getattr(settings, f"agent_steps_{effort}")
    time_limit, reserve = _time_limits(budget, timeout)
    deadline = asyncio.get_running_loop().time() + time_limit
    steps: list[AgentStep] = []
    sources: list[str] = []
    visited: set[str] = set()
    total_tokens = 0

    context_parts: list[str] = []
    seen_text: list[str] = []
    trusted_hosts = {urlsplit(u).hostname or "" for u in urls} | set(_HOST_RE.findall(prompt.lower()))
    trusted_hosts.discard("")
    last_error = ""
    partial: dict | None = None

    def _may_visit(url: str) -> bool:
        if allowed_domains or not seen_text or (trusted_hosts and _domain_ok(url, list(trusted_hosts))):
            return True
        bare = url.split("#")[0].rstrip("/")
        return any(bare in text for text in seen_text)

    def _reject(url: str, why: str) -> None:
        steps.append(AgentStep(action="fetch", url=url, reason=why))
        context_parts.append(f"### Note\n{url} was not read ({why}). Do not request it again.")

    async def _do_fetch(url: str, reason: str) -> None:
        nonlocal total_tokens
        if url in visited:
            return _reject(url, "rejected: already requested")
        if not _domain_ok(url, allowed_domains):
            return _reject(url, "rejected: off allowed_domains")
        if not _may_visit(url):
            return _reject(url, "rejected: URL does not appear in the content read so far")
        visited.add(url)
        try:
            md = await _fetch_markdown(url, timeout, browser_pool, allowed_domains, proxy_pool)
        except Exception as exc:
            logger.warning("agent_fetch_failed", url=redact_url_creds(url), error=str(exc))
            return _reject(url, f"fetch failed: {type(exc).__name__}")
        try:
            await index.upsert(url, md)
        except Exception:
            pass
        seen_text.append(md)
        md = md[:_PAGE_CHARS]
        context_parts.append(f"### Source: {url}\n{md}")
        sources.append(url)
        tok = max(1, len(md) // 4)
        total_tokens += tok
        steps.append(AgentStep(action="fetch", url=url, reason=reason, tokens=tok))

    def _context(task: str) -> str:
        room = prompt_limit - len(task) - 1_000
        return _build_context(context_parts, min(max(room, 1_000), settings.agent_token_cap * 4))

    schema_text = orjson.dumps(json_schema, default=str).decode() if json_schema else ""

    async def _research() -> AgentResponse | None:
        """Take steps until the model finishes with a valid answer. None when the budget runs out first."""
        nonlocal last_error, partial
        seeds = list(dict.fromkeys(urls))[:budget]
        for url in seeds:
            await _do_fetch(url, "seed URL")

        for _ in range(max(budget - len(seeds), 1)):
            if total_tokens > settings.agent_token_cap:
                return None
            step_prompt = (
                f"GOAL: {prompt}\n\n"
                f"You are a web-research agent. Decide the single next action.\n"
                f"- action='search' with a 'query' to find candidate URLs (use when you have no useful content yet).\n"
                f"- action='fetch' with a 'url' to read a page (only URLs that appear in the content above).\n"
                f"- action='finish' with 'data' once you can satisfy the goal"
                f"{' and the required schema' if json_schema else ''}.\n"
                f"Pages already read: {sources or 'none'}."
            )
            if json_schema:
                step_prompt += f"\n\nThe final 'data' must satisfy this JSON schema:\n{schema_text}"

            try:
                decision = await provider.extract(_context(step_prompt), step_prompt, schema_hint=_TOOL_SCHEMA)
            except LLMNotConfiguredError:
                raise
            except Exception as exc:
                logger.warning("agent_step_llm_failed", error=str(exc))
                last_error = f"LLM call failed: {exc}"
                steps.append(AgentStep(action="finish", reason=f"llm error: {type(exc).__name__}"))
                return None

            if not isinstance(decision, dict):
                decision = {}
            action = str(decision.get("action", "")).lower()
            reason = str(decision.get("reason", ""))[:200]

            if action == "finish":
                data = decision.get("data")
                ok, err = _validate(data, json_schema)
                steps.append(AgentStep(action="finish", reason=reason))
                if ok:
                    return AgentResponse(success=True, data=data, sources=sources, steps=steps, total_tokens=total_tokens)
                last_error = err or ""
                partial = data if isinstance(data, dict) else partial
                context_parts.append(f"### Validation error\n{err}. Revise and finish again.")
                continue

            if action == "search":
                query = str(decision.get("query") or prompt)
                try:
                    serp = await search_provider.search(query, num_results=5)
                    found = [r for r in serp.get("results", []) if _domain_ok(r["link"], allowed_domains)]
                    listing = "\n".join(f"{r['link']} | {r.get('title', '')} | {r.get('snippet', '')[:300]}" for r in found)
                    context_parts.append(f"### Search results for {query!r}\n{listing or '(none)'}")
                    seen_text.append(listing)
                    steps.append(AgentStep(action="search", query=query, reason=reason))
                except Exception as exc:
                    steps.append(AgentStep(action="search", query=query, reason=f"search failed: {type(exc).__name__}"))
                    context_parts.append(f"### Note\nThe search for {query!r} failed.")
                continue

            if action == "fetch":
                url = decision.get("url")
                if not url:
                    steps.append(AgentStep(action="fetch", reason="no url provided"))
                    continue
                await _do_fetch(str(url), reason)
                continue

            steps.append(AgentStep(action=action or "unknown", reason="unrecognized action"))
            context_parts.append("### Note\nThe last reply had no valid 'action'. Use search, fetch or finish.")
        return None

    timed_out = False
    try:
        async with asyncio.timeout_at(deadline - reserve):
            finished = await _research()
        if finished:
            return finished
    except TimeoutError:
        timed_out = True
        logger.warning("agent_time_limit", seconds=time_limit, steps=len(steps))

    if seen_text:
        final_prompt = f"{prompt}\n\nReturn the best answer you can from the content above as a JSON object."
        try:
            async with asyncio.timeout_at(deadline):
                data = await provider.extract(_context(final_prompt + schema_text), final_prompt, schema_hint=json_schema)
            ok, err = _validate(data, json_schema)
            if ok:
                return AgentResponse(success=True, data=data, sources=sources, steps=steps, total_tokens=total_tokens)
            last_error = err or last_error
            partial = data if isinstance(data, dict) else partial
        except Exception as exc:
            logger.warning("agent_final_llm_failed", error=str(exc))
            last_error = f"LLM call failed: {str(exc) or type(exc).__name__}"

    ended = f"agent reached its {time_limit:.0f}s time limit" if timed_out else "agent exhausted its step budget"
    return AgentResponse(
        success=False,
        data=partial if timed_out else None,
        sources=sources,
        steps=steps,
        total_tokens=total_tokens,
        error=f"{ended} without a valid result" + (f" ({last_error[:300]})" if last_error else ""),
    )
