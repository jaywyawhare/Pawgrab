from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import orjson
import regex

from pawgrab.ai import chunking
from pawgrab.ai.extractor import _merge_results, get_provider
from pawgrab.ai.output import LLMNotConfiguredError, schema_error
from pawgrab.config import settings
from pawgrab.engine.cleaner import selector_warning
from pawgrab.engine.diff import content_hash
from pawgrab.engine.hooks import ResultCapture
from pawgrab.engine.monitor_diff import clean_lines, data_change, settled_data, settled_text, text_change
from pawgrab.engine.robots import crawl_hints
from pawgrab.engine.scrape_service import scrape_url
from pawgrab.engine.search_provider import _normalize_url
from pawgrab.engine.search_provider import search as run_search
from pawgrab.engine.sitemap import _MAX_SITEMAPS, _SITEMAP_PATHS, _body_text, _get
from pawgrab.exceptions import ErrorCode
from pawgrab.models.common import OutputFormat
from pawgrab.utils.rate_limiter import wait_for_slot
from pawgrab.utils.url import get_base_url
from pawgrab.utils.url_safety import host_matches, site_of
from pawgrab.utils.xmlsafe import safe_fromstring

_SCRAPE_TIMEOUT_MS = 60_000
_MAX_URLS = 10_000
_MAX_READ_URLS = 200_000
_MAX_LISTED_URLS = 200
_MAX_SEEN = 1_000
_MAX_URL_CHARS = 2_048
_FILTER_BUDGET_S = 20.0
_LOGIN_RE = regex.compile(r"/(?:log-?in|sign-?in|sso|consent|captcha)(?:[/?.]|$)", regex.IGNORECASE)


class CheckError(Exception):
    def __init__(self, message: str, code: ErrorCode = ErrorCode.FETCH_FAILED):
        self.code = code
        super().__init__(message)


async def _read_page(target: dict, fmt: OutputFormat, old: dict | None, pools: dict) -> tuple[str, bool]:
    """Read the watched part of a page, rendered if its snapshot was; anything but the real page raises CheckError.
    @return tuple - the text, and whether a browser rendered it
    """
    wait_for_js = True if old and old["rendered"] else target["wait_for_js"]
    fetched = ResultCapture()
    selector = ", ".join(target.get("include_selectors", [])) or None
    options = {
        "formats": [fmt],
        "timeout": _SCRAPE_TIMEOUT_MS,
        "css_selector": selector,
        "excluded_selector": ", ".join(target.get("exclude_selectors", [])) or None,
        "only_main_content": target.get("only_main_content", True),
        "cache_ttl": 0,
        "save": False,
        "hooks": fetched,
        **pools,
    }
    response = await scrape_url(target["url"], wait_for_js=wait_for_js, **options)
    if not response.success and "requires JavaScript" in (response.error or "") and pools["browser_pool"] and wait_for_js is None:
        response = await scrape_url(target["url"], wait_for_js=True, **options)
    metadata = response.metadata
    if not response.success:
        raise CheckError(response.error or "The page could not be read")
    if (metadata.status_code or 0) >= 400:
        raise CheckError(f"The page returned HTTP {metadata.status_code}")
    if metadata.content_source:
        raise CheckError("The page was blocked")
    if wait_for_js and not fetched.result.used_browser and fetched.result.content_bytes is None:
        raise CheckError("The page must be rendered, but no browser is available", ErrorCode.BROWSER_UNAVAILABLE)
    if _LOGIN_RE.search(urlparse(response.url).path) and not _LOGIN_RE.search(urlparse(target["url"]).path):
        raise CheckError("The page redirected to a login or consent page")
    if selector and any(selector_warning(selector, match) in response.warnings for match in ("relaxed", "none")):
        raise CheckError("None of the include_selectors matched the page")
    try:
        text = await asyncio.to_thread(clean_lines, response.markdown or response.text or "", target["ignore_patterns"])
    except TimeoutError:
        raise CheckError("An ignore pattern took too long on this page", ErrorCode.VALIDATION_ERROR) from None
    if not text:
        raise CheckError("The page has no text to compare")
    return text, fetched.result.used_browser


class PageCheck:
    async def capture(self, target: dict, old: dict | None, pools: dict) -> dict:
        text, rendered = await _read_page(target, OutputFormat.TEXT, old, pools)
        return {"text": text, "rendered": rendered}

    def compare(self, target: dict, old: dict, first: dict, second: dict) -> tuple[dict, dict | None]:
        text = settled_text(old["text"], first["text"], second["text"])
        if text == old["text"]:
            return old, None
        change = text_change(old["text"], text)
        return {**second, "text": text}, {**change, "summary": f"{target['url']} changed: {change['added_count']} lines added, {change['removed_count']} removed"}


class ExtractCheck:
    async def capture(self, target: dict, old: dict | None, pools: dict) -> dict:
        """Extract the fields, or reuse the stored ones while the page text is the same."""
        text, rendered = await _read_page(target, OutputFormat.MARKDOWN, old, pools)
        page_hash = content_hash(text)
        if old and old["page_hash"] == page_hash:
            return old
        return {"data": await _extract(text, target["prompt"], target["json_schema"]), "page_hash": page_hash, "rendered": rendered}

    def compare(self, target: dict, old: dict, first: dict, second: dict) -> tuple[dict, dict | None]:
        """Report the fields both extractions agree on; while some disagree, the page is read again next time."""
        data = settled_data(old["data"], first["data"], second["data"])
        page_hash = second["page_hash"] if data == second["data"] else old["page_hash"]
        change = data_change(old["data"], data)
        total = change["added_count"] + change["removed_count"] + change["modified_count"]
        if not total:
            return {**second, "data": old["data"], "page_hash": page_hash}, None
        return {**second, "data": data, "page_hash": page_hash}, {**change, "summary": f"{total} fields of {target['url']} changed"}


async def _extract(text: str, prompt: str, schema: dict) -> dict:
    """Extract from a page, up to PAWGRAB_LLM_MAX_CHUNKS parts; a failed part raises, since missing fields would look like a change."""
    provider = get_provider()
    room = max(2_000, await provider.prompt_limit() - len(prompt) - len(orjson.dumps(schema)) - 500)
    chunks = chunking.split_by_chars(text, room)[: settings.llm_max_chunks]
    data = _merge_results([await provider.extract(chunk, prompt, json_schema=schema) for chunk in chunks])
    if isinstance(data, dict):
        data = {name: value for name, value in data.items() if value is not None or name in schema.get("required", [])}
    if error := schema_error(data, schema):
        raise CheckError(f"The extracted data does not match the schema: {error[:300]}", ErrorCode.EXTRACTION_FAILED)
    try:
        orjson.dumps(data)
    except TypeError:
        raise CheckError("The extracted data holds a number or text that JSON cannot carry", ErrorCode.EXTRACTION_FAILED) from None
    return data


class SitemapCheck:
    async def capture(self, target: dict, old: dict | None, pools: dict) -> dict:
        roots = await _sitemap_roots(target["url"], old["roots"] if old else [])
        found, files = await _read_sitemaps(roots, old["files"] if old else [])
        urls = await asyncio.to_thread(_watched_urls, found, target)
        if len(urls) > _MAX_URLS:
            raise CheckError(f"{len(urls)} URLs match, more than the {_MAX_URLS} a monitor can watch; narrow them with include_path_patterns")
        return {"roots": roots, "files": files, "urls": urls}

    def compare(self, target: dict, old: dict, first: dict, second: dict) -> tuple[dict, dict | None]:
        """Count only URLs that both reads agree on, since a sitemap may be read while it is rebuilt."""
        known, one, two = set(old["urls"]), set(first["urls"]), set(second["urls"])
        added, removed = sorted((one & two) - known), sorted(known - one - two)
        new = {**second, "urls": sorted((known - set(removed)) | set(added))}
        if not added and not removed:
            return new, None
        return new, {
            "summary": f"{len(added)} URLs added to and {len(removed)} removed from the sitemap of {target['url']}",
            "added_urls": added[:_MAX_LISTED_URLS],
            "removed_urls": removed[:_MAX_LISTED_URLS],
            "added_count": len(added),
            "removed_count": len(removed),
            "truncated": max(len(added), len(removed)) > _MAX_LISTED_URLS,
        }


async def _fetch_sitemap(url: str) -> str | None:
    """Text of a sitemap, None when the site says it does not exist."""
    await wait_for_slot(url)
    response = await _get(url)
    if response.status_code in (404, 410):
        return None
    if response.status_code != 200:
        raise CheckError(f"The sitemap {url} returned HTTP {response.status_code}")
    return _body_text(response)


async def _sitemap_roots(url: str, known: list[str]) -> list[str]:
    """Sitemaps to start from: the file itself, those in robots.txt, those used before, or a usual address."""
    if urlparse(url).path.lower().endswith((".xml", ".xml.gz")):
        return [url]
    _, declared = await crawl_hints(url)
    if declared or known:
        return declared[:_MAX_SITEMAPS] or known
    for path in _SITEMAP_PATHS:
        if await _fetch_sitemap(get_base_url(url) + path) is not None:
            return [get_base_url(url) + path]
    raise CheckError("The site has no sitemap")


async def _read_sitemaps(roots: list[str], known: list[str]) -> tuple[list[str], list[str]]:
    """Read sitemaps and all their children; one that cannot be read raises, since its URLs would look removed.
    @param known list[str] - sitemaps read before; a missing one is an error only if it is among them
    @return tuple - the page URLs, and the sitemaps that hold them
    """
    queue, seen, urls, files = list(dict.fromkeys(roots)), set(roots), [], []
    for url in queue:
        text = await _fetch_sitemap(url)
        if text is None:
            if url in known:
                raise CheckError(f"The sitemap {url} is listed but no longer exists")
            continue
        files.append(url)
        try:
            root = await asyncio.to_thread(safe_fromstring, text.strip())
        except Exception as exc:
            raise CheckError(f"The sitemap {url} is not valid XML") from exc
        kind = root.tag.rsplit("}", 1)[-1]
        if kind not in ("urlset", "sitemapindex"):
            raise CheckError(f"{url} is not a sitemap")
        locs = [loc.text.strip() for entry in root for loc in entry if loc.tag.rsplit("}", 1)[-1] == "loc" and loc.text]
        if kind == "sitemapindex":
            children = [child for child in dict.fromkeys(locs) if child not in seen]
            seen.update(children)
            queue.extend(children)
        else:
            urls.extend(locs)
        if len(queue) > _MAX_SITEMAPS or len(urls) > _MAX_READ_URLS:
            raise CheckError(f"The site has more than {_MAX_SITEMAPS} sitemaps or {_MAX_READ_URLS} URLs; watch one of its sitemap files instead")
    if not files:
        raise CheckError("The sitemap does not exist")
    return urls, files


def _watched_urls(urls: list[str], target: dict) -> list[str]:
    """The site's URLs that pass the path patterns, normalized and sorted."""
    site = site_of(urlparse(target["url"]).hostname or "")
    include, exclude = target["include_path_patterns"], target["exclude_path_patterns"]
    deadline, on_site = time.monotonic() + _FILTER_BUDGET_S, False

    def matches(patterns: list[str], path: str) -> bool:
        return any(regex.search(pattern, path, timeout=max(0.001, deadline - time.monotonic())) for pattern in patterns)

    kept = set()
    for url in urls:
        try:
            parsed = urlparse(url)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or site_of(parsed.hostname or "") != site:
            continue
        on_site = True
        try:
            wanted = len(url) <= _MAX_URL_CHARS and (not include or matches(include, parsed.path)) and not matches(exclude, parsed.path)
        except TimeoutError:
            raise CheckError("The path patterns took too long on this sitemap", ErrorCode.VALIDATION_ERROR) from None
        if wanted:
            kept.add(parsed._replace(netloc=parsed.netloc.lower(), path=parsed.path.rstrip("/") or "/", fragment="").geturl())
    if urls and not on_site:
        raise CheckError(f"The sitemap lists no pages of {site}; give a URL on the site whose pages it lists")
    return sorted(kept)


class SearchCheck:
    async def capture(self, target: dict, old: dict | None, pools: dict) -> dict:
        """Search results by normalized URL, with the engines that answered. Reads twice as deep as it reports, since ranks near the cut keep swapping."""
        found = await run_search(target["query"], num_results=target["num_results"] * 2, time_range=target["time_range"], region=target["region"])
        if not found["results"]:
            raise CheckError("No search engine returned results", ErrorCode.SEARCH_FAILED)
        include, exclude = target["include_domains"], target["exclude_domains"]
        hits = [
            {"url": item["link"], "title": item["title"][:300], "snippet": item["snippet"][:300], "engines": item["engines"]}
            for item in found["results"]
            if (not include or host_matches(item["link"], *include)) and not host_matches(item["link"], *exclude)
        ]
        return {"seen": {_normalize_url(hit["url"]): {**hit, "top": i < target["num_results"]} for i, hit in enumerate(hits)}, "engines": found["served_by"]}

    def compare(self, target: dict, old: dict, first: dict, second: dict) -> tuple[dict, dict | None]:
        """Report top results not seen before that both searches return. An engine that answers for the first time only adds to the known results."""
        fresh = {key: hit for key, hit in second["seen"].items() if key not in old["seen"] and set(hit["engines"]) & set(old["engines"])}
        hits = [hit for key, hit in fresh.items() if hit["top"] and key in first["seen"]]
        current = {key: hit for key, hit in second["seen"].items() if key not in fresh or hit in hits}
        seen = {**{key: hit for key, hit in old["seen"].items() if key not in current}, **current}
        new = {"seen": dict(list(seen.items())[-_MAX_SEEN:]), "engines": sorted({*old["engines"], *second["engines"]})}
        return new, _search_change(target, hits) if hits else None


def _search_change(target: dict, hits: list[dict]) -> dict:
    return {
        "summary": f'{len(hits)} new results for "{target["query"]}"',
        "new_results": [{name: hit[name] for name in ("url", "title", "snippet")} for hit in hits],
        "added_count": len(hits),
    }


CHECKS = {"page": PageCheck(), "extract": ExtractCheck(), "sitemap": SitemapCheck(), "search": SearchCheck()}

_JUDGE_PROMPT = """The content is a change found on a monitored {kind}: lines starting with + are new, lines starting with - are gone.
Decide whether the change matters for this goal, stated by the owner of the monitor:
{goal}
Set matters to true only if the change is what the goal asks about. Give the reason in one sentence."""
_SEARCH_JUDGE_PROMPT = "\nEach new line is a numbered search result. List in relevant the numbers of the results that match the goal."


def _evidence(change: dict) -> str:
    """A change as text for the judge."""
    if hits := change.get("new_results"):
        return "\n".join(f"+ {i}. {hit['title']} | {hit['url']} | {hit['snippet']}" for i, hit in enumerate(hits, 1))
    if fields := change.get("fields"):
        return "\n".join(f"{item['path']} {item['change']}\n- {orjson.dumps(item.get('old')).decode()}\n+ {orjson.dumps(item.get('new')).decode()}" for item in fields)
    return change.get("diff") or "\n".join([f"+ {url}" for url in change["added_urls"]] + [f"- {url}" for url in change["removed_urls"]])


async def judge(goal: str, target: dict, change: dict) -> tuple[dict | None, dict]:
    """Ask the LLM whether a change matters.
    @return tuple - the change, narrowed to the relevant search results or None, and the verdict
    """
    search = target["type"] == "search"
    properties = {"matters": {"type": "boolean"}, "reason": {"type": "string"}, **({"relevant": {"type": "array", "items": {"type": "integer"}}} if search else {})}
    schema = {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
    prompt = _JUDGE_PROMPT.format(kind=target["type"], goal=goal) + (_SEARCH_JUDGE_PROMPT if search else "")
    try:
        verdict = await get_provider().extract(_evidence(change), prompt, json_schema=schema)
    except LLMNotConfiguredError:
        raise
    except Exception as exc:
        raise CheckError(f"The LLM did not judge the change: {type(exc).__name__}", ErrorCode.LLM_UNAVAILABLE) from exc
    if error := schema_error(verdict, schema):
        raise CheckError(f"The LLM gave no usable verdict: {error[:300]}", ErrorCode.LLM_UNAVAILABLE)
    judgment = {"matters": verdict["matters"], "reason": verdict["reason"][:1000]}
    if search and verdict["matters"]:
        relevant = [hit for i, hit in enumerate(change["new_results"], 1) if i in verdict["relevant"]]
        change = _search_change(target, relevant)
        judgment["matters"] = bool(relevant)
    return (change if judgment["matters"] else None), judgment
