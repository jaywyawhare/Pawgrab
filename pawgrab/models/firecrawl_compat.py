from __future__ import annotations

import re
from typing import Any, Literal

import orjson
import soupsieve
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator, model_validator
from pydantic.alias_generators import to_camel

from pawgrab.models.scrape import ActionType, PageAction

MAX_TIMEOUT_MS = 120_000
MAX_CRAWL_PAGES = 500
MAX_CRAWL_DEPTH = 10
MAX_BATCH_URLS = 100
MAX_MAP_LINKS = 10_000

_HTTP_URL = TypeAdapter(HttpUrl)
_NOTHING: tuple = ()
_OFF = (False,)

_UNSUPPORTED_COMMON: dict[str, tuple] = {
    "zeroDataRetention": _OFF,
    "threatProtection": _NOTHING,
    "auditMetadata": _NOTHING,
    "domainTools": _OFF,
    "toolDetail": ("compact",),
}
_UNSUPPORTED_SCRAPE: dict[str, tuple] = {
    **_UNSUPPORTED_COMMON,
    "onlyCleanContent": _OFF,
    "minAge": _NOTHING,
    "mobile": _OFF,
    "viewport": _NOTHING,
    "colorScheme": _NOTHING,
    "dismissCookies": _OFF,
    "dismissPopups": _OFF,
    "includeFrames": ("auto",),
    "timeoutBehavior": ("fail",),
    "parsers": (["pdf"], [{"type": "pdf"}]),
    "location": ({},),
    "useMock": _NOTHING,
    "lockdown": _OFF,
    "webBotAuth": _OFF,
    "checkPromptInjection": _OFF,
    "redactPII": _OFF,
    "profile": _NOTHING,
    "alexandria": _NOTHING,
}
_UNSUPPORTED_CRAWL: dict[str, tuple] = {
    **_UNSUPPORTED_COMMON,
    "prompt": ("",),
    "webhook": _NOTHING,
    "ignoreQueryParameters": _OFF,
    "regexOnFullURL": _OFF,
    "deduplicateSimilarURLs": (True,),
    "allowExternalLinks": _OFF,
    "allowSubdomains": _OFF,
    "ignoreRobotsTxt": _OFF,
    "robotsUserAgent": _NOTHING,
}
_UNSUPPORTED_BATCH: dict[str, tuple] = {**_UNSUPPORTED_SCRAPE, "webhook": _NOTHING, "appendToId": _NOTHING}
_UNSUPPORTED_MAP: dict[str, tuple] = {
    **_UNSUPPORTED_COMMON,
    "location": ({},),
    "headers": ({},),
    "useMock": _NOTHING,
    "allowExternalLinks": _OFF,
}
_UNSUPPORTED_SEARCH: dict[str, tuple] = {
    **_UNSUPPORTED_COMMON,
    "categories": ([],),
    "location": _NOTHING,
    "date": _NOTHING,
    "filter": _NOTHING,
    "lane": ("instant",),
    "enrichment": _OFF,
    "enterprise": ([],),
    "asyncScraping": _OFF,
}

_FORMATS: dict[str, dict[str, tuple]] = {
    "markdown": {"includeLinks": (True,), "includeImages": (True,)},
    "html": {},
    "rawHtml": {},
    "images": {"detailed": _OFF, "enrich": ([],), "dedupe": ("none",)},
    "summary": {},
    "links": {},
    "screenshot": {"settleAnimations": _OFF, "format": ("png",)},
    "json": {"checkPromptInjection": _OFF},
    "question": {},
    "query": {"mode": ("freeform",)},
}
_FORMAT_ARGS: dict[str, set[str]] = {
    "links": {"includeText"},
    "screenshot": {"fullPage"},
    "json": {"prompt", "schema"},
    "question": {"question"},
    "query": {"prompt"},
}
_ACTION_KEYS: dict[str, set[str]] = {
    "wait": {"milliseconds", "selector"},
    "click": {"selector", "all"},
    "write": {"text"},
    "press": {"key"},
    "scroll": {"direction", "amount"},
    "executeJavascript": {"script"},
}


def _is_harmless(value: Any, harmless: tuple) -> bool:
    return value is None or any(type(value) is type(h) and value == h for h in harmless)


def _drop_unsupported(data: Any, table: dict[str, tuple]) -> Any:
    """Drop nulls and no-op values of unsupported options, rejecting any other value.

    @param table dict - accepted no-op values by option name
    """
    if not isinstance(data, dict):
        return data
    kept = dict(data)
    rejected = [key for key, harmless in table.items() if key in kept and not _is_harmless(kept.pop(key), harmless)]
    if rejected:
        raise ValueError(f"Not supported by Pawgrab's Firecrawl compatibility API: {', '.join(rejected)}")
    return {k: v for k, v in kept.items() if v is not None}


def _with_scheme(url: Any) -> Any:
    """Prefix a URL that has no scheme with http://."""
    if isinstance(url, str) and not re.match(r"^[a-z][a-z0-9+.-]*://", url.strip(), re.IGNORECASE):
        return f"http://{url.strip()}"
    return url.strip() if isinstance(url, str) else url


def valid_url(url: str) -> str:
    """Return *url* with a scheme, or raise when it is not an http(s) URL."""
    url = _with_scheme(url)
    _HTTP_URL.validate_python(url)
    return url


class _CompatModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=False, extra="forbid")


class _RequestInfo(_CompatModel):
    origin: str | None = None
    integration: str | None = None


class FormatSpec(BaseModel):
    type: str
    include_text: bool = False
    full_page: bool = False
    prompt: str | None = None
    json_schema: dict[str, Any] | None = None

    @classmethod
    def parse(cls, raw: Any) -> FormatSpec:
        spec = {"type": raw} if isinstance(raw, str) else raw
        if not isinstance(spec, dict) or not isinstance(spec.get("type"), str):
            raise ValueError("each format must be a string or an object with a 'type'")
        spec = {k: v for k, v in spec.items() if v is not None}
        kind = spec.pop("type")
        if kind == "screenshot@fullPage":
            kind, spec = "screenshot", {**spec, "fullPage": True}
        if kind not in _FORMATS:
            raise ValueError(f"format '{kind}' is not supported by Pawgrab (supported: {', '.join(_FORMATS)})")
        args = _FORMAT_ARGS.get(kind, set())
        rejected = [k for k, v in spec.items() if k not in args and not _is_harmless(v, _FORMATS[kind].get(k, _NOTHING))]
        if rejected:
            raise ValueError(f"format '{kind}' option(s) not supported by Pawgrab: {', '.join(rejected)}")
        prompt = spec.get("question") if kind == "question" else spec.get("prompt")
        if kind in ("question", "query") and not (prompt or "").strip():
            raise ValueError(f"format '{kind}' requires a non-empty '{'question' if kind == 'question' else 'prompt'}'")
        if kind == "json" and not (prompt or spec.get("schema")):
            raise ValueError("format 'json' requires a 'prompt' or a 'schema'")
        return cls(
            type="question" if kind == "query" else kind,
            include_text=spec.get("includeText", False),
            full_page=spec.get("fullPage", False),
            prompt=prompt,
            json_schema=spec.get("schema"),
        )


def _js_action(script: str) -> PageAction:
    return PageAction(type=ActionType.EXECUTE_JS, text=script)


def _translate_action(raw: Any) -> PageAction:
    """Turn one Firecrawl action into the equivalent Pawgrab page action."""
    if not isinstance(raw, dict):
        raise ValueError("each action must be an object with a 'type'")
    action = {k: v for k, v in raw.items() if v is not None}
    kind = action.pop("type", None)
    if kind not in _ACTION_KEYS:
        raise ValueError(f"action '{kind}' is not supported by Pawgrab (supported: {', '.join(_ACTION_KEYS)})")
    rejected = sorted(set(action) - _ACTION_KEYS[kind])
    if rejected:
        raise ValueError(f"action '{kind}' option(s) not supported by Pawgrab: {', '.join(rejected)}")
    match kind:
        case "wait":
            if ("milliseconds" in action) == ("selector" in action):
                raise ValueError("action 'wait' requires exactly one of 'milliseconds' or 'selector'")
            if "selector" in action:
                return PageAction(type=ActionType.WAIT_FOR, selector=action["selector"])
            return PageAction(type=ActionType.WAIT, amount=action["milliseconds"])
        case "click":
            if action.get("all"):
                raise ValueError("action 'click' option 'all' is not supported by Pawgrab")
            return PageAction(type=ActionType.CLICK, selector=action.get("selector"))
        case "write":
            return _js_action(f"document.execCommand('insertText', false, {orjson.dumps(str(action.get('text', ''))).decode()})")
        case "press":
            return PageAction(type=ActionType.PRESS_KEY, text=action.get("key"))
        case "scroll":
            direction, amount = action.get("direction", "down"), action.get("amount", "viewport")
            if direction not in ("up", "down"):
                raise ValueError("action 'scroll' supports only the directions 'up' and 'down'")
            if isinstance(amount, int):
                return PageAction(type=ActionType.SCROLL, direction=direction, amount=amount)
            if amount not in ("viewport", "max"):
                raise ValueError("action 'scroll' amount must be an integer, 'viewport' or 'max'")
            distance = "window.innerHeight" if amount == "viewport" else "document.documentElement.scrollHeight"
            return _js_action(f"window.scrollBy(0, {'-' if direction == 'up' else ''}{distance})")
    return _js_action(action.get("script", ""))


class ScrapeOptions(_CompatModel):
    formats: list[FormatSpec] = Field(default_factory=lambda: [FormatSpec(type="markdown")])
    headers: dict[str, str] | None = Field(default=None, max_length=100)
    include_tags: list[str] | None = Field(default=None, max_length=200)
    exclude_tags: list[str] | None = Field(default=None, max_length=200)
    only_main_content: bool = True
    timeout: int = Field(default=60_000, ge=1000, le=300_000)
    wait_for: int | str = 0
    actions: list[PageAction] | None = Field(default=None, max_length=50)
    skip_tls_verification: bool = False
    remove_base64_images: bool = Field(default=True, alias="removeBase64Images")
    block_ads: bool = True
    fast_mode: bool = False
    proxy: Literal["basic", "auto", "stealth", "enhanced"] = "auto"
    max_age: int | None = Field(default=None, ge=0)
    store_in_cache: bool = True

    @model_validator(mode="before")
    @classmethod
    def _reject_unsupported(cls, data: Any) -> Any:
        return _drop_unsupported(data, _UNSUPPORTED_SCRAPE)

    @field_validator("formats", mode="before")
    @classmethod
    def _parse_formats(cls, value: Any) -> Any:
        if not isinstance(value, list):
            raise ValueError("formats must be a list")
        specs = [FormatSpec.parse(item) for item in value]
        kinds = [s.type for s in specs]
        for kind in ("screenshot", "json", "question"):
            if kinds.count(kind) > 1:
                raise ValueError(f"only one '{kind}' format is supported per request")
        return specs

    @field_validator("actions", mode="before")
    @classmethod
    def _parse_actions(cls, value: Any) -> Any:
        return [_translate_action(item) for item in value] if isinstance(value, list) else value

    @field_validator("exclude_tags", "include_tags")
    @classmethod
    def _plain_selectors(cls, value: list[str] | None) -> list[str] | None:
        for selector in value or []:
            try:
                soupsieve.compile(selector)
            except Exception as exc:
                raise ValueError(f"'{selector}' is not a valid CSS selector") from exc
        return value

    @field_validator("wait_for", mode="before")
    @classmethod
    def _bound_wait(cls, value: Any) -> Any:
        if isinstance(value, bool) or (isinstance(value, int) and not 0 <= value <= 60_000):
            raise ValueError("waitFor must be 0-60000 milliseconds or a CSS selector")
        if isinstance(value, str) and not value.strip():
            raise ValueError("waitFor selector must not be empty")
        return value

    @model_validator(mode="after")
    def _wait_fits_timeout(self):
        if isinstance(self.wait_for, int) and self.wait_for > self.timeout / 2:
            raise ValueError("waitFor must not exceed half of timeout")
        return self

    def format(self, kind: str) -> FormatSpec | None:
        return next((f for f in self.formats if f.type == kind), None)

    def job_blockers(self) -> list[str]:
        """Options that crawl and batch jobs cannot apply."""
        ignorable = {"formats", "timeout", "max_age", "store_in_cache", "block_ads", "fast_mode", "proxy", "origin", "integration"}
        scrape_fields = ScrapeOptions.model_fields
        blockers = [f"formats.{f.type}" for f in self.formats if f.type not in ("markdown", "html")]
        for name, field in scrape_fields.items():
            if name not in ignorable and getattr(self, name) not in (field.default, None, [], {}):
                blockers.append(field.alias or name)
        return blockers


class _TargetUrl(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return valid_url(value)


class ScrapeRequest(_TargetUrl, ScrapeOptions, _RequestInfo):
    pass


class BatchScrapeRequest(ScrapeOptions, _RequestInfo):
    urls: list[str] = Field(min_length=1)
    ignore_invalid_urls: bool = Field(default=True, alias="ignoreInvalidURLs")
    max_concurrency: int | None = Field(default=None, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _reject_unsupported_batch(cls, data: Any) -> Any:
        return _drop_unsupported(data, _UNSUPPORTED_BATCH)

    @field_validator("urls")
    @classmethod
    def _bound_urls(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_BATCH_URLS:
            raise ValueError(f"Pawgrab accepts at most {MAX_BATCH_URLS} URLs per batch; split the list")
        return value


class CrawlRequest(_TargetUrl, _RequestInfo):
    include_paths: list[str] = Field(default_factory=list, max_length=50)
    exclude_paths: list[str] = Field(default_factory=list, max_length=50)
    max_discovery_depth: int | None = Field(default=None, ge=0, le=MAX_CRAWL_DEPTH)
    limit: int | None = Field(default=None, ge=1, le=MAX_CRAWL_PAGES)
    crawl_entire_domain: bool = False
    sitemap: Literal["skip", "include"] = "include"
    delay: float | None = Field(default=None, gt=0, le=0.3)
    max_concurrency: int | None = Field(default=None, ge=1)
    scrape_options: ScrapeOptions = Field(default_factory=ScrapeOptions)

    @model_validator(mode="before")
    @classmethod
    def _reject_unsupported(cls, data: Any) -> Any:
        return _drop_unsupported(data, _UNSUPPORTED_CRAWL)

    @field_validator("include_paths", "exclude_paths")
    @classmethod
    def _compile_patterns(cls, value: list[str]) -> list[str]:
        for pattern in value:
            try:
                re.compile(f"(?=.*(?:{pattern}))")
            except re.error as exc:
                raise ValueError(f"'{pattern}' is not a valid regular expression: {exc}") from exc
        return value


class MapRequest(_TargetUrl, _RequestInfo):
    search: str | None = None
    sitemap: Literal["include", "only"] = "include"
    include_subdomains: bool = True
    ignore_query_parameters: bool = True
    filter_by_path: bool = True
    ignore_cache: bool = False
    limit: int = Field(default=5000, ge=1, le=MAX_MAP_LINKS)
    timeout: int | None = Field(default=None, gt=0)

    @model_validator(mode="before")
    @classmethod
    def _reject_unsupported(cls, data: Any) -> Any:
        return _drop_unsupported(data, _UNSUPPORTED_MAP)


class SearchRequest(_RequestInfo):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=10, ge=1, le=100)
    sources: list[Literal["web", "news", "images"]] = Field(default_factory=lambda: ["web"])
    include_domains: list[str] | None = Field(default=None, max_length=50)
    exclude_domains: list[str] | None = Field(default=None, max_length=50)
    tbs: Literal["qdr:d", "qdr:w", "qdr:m", "qdr:y"] | None = None
    country: str = Field(default="us", pattern=r"^[A-Za-z]{2}$")
    lang: str = Field(default="en", pattern=r"^[A-Za-z]{2}$")
    safe: bool = False
    timeout: int = Field(default=60_000, ge=1000, le=300_000)
    ignore_invalid_urls: bool = Field(default=False, alias="ignoreInvalidURLs")
    highlights: bool = False
    scrape_options: ScrapeOptions | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_unsupported(cls, data: Any) -> Any:
        kept = _drop_unsupported(data, _UNSUPPORTED_SEARCH)
        if isinstance(kept, dict) and isinstance(kept.get("scrapeOptions"), dict) and not kept["scrapeOptions"].get("formats"):
            kept.pop("scrapeOptions")
        return kept

    @field_validator("sources", mode="before")
    @classmethod
    def _source_names(cls, value: Any) -> Any:
        names = []
        for source in value if isinstance(value, list) else []:
            if isinstance(source, dict):
                extra = [k for k, v in source.items() if k != "type" and v is not None]
                if extra:
                    raise ValueError(f"per-source option(s) not supported by Pawgrab: {', '.join(extra)}")
                source = source.get("type")
            names.append(source)
        return list(dict.fromkeys(names)) or value
