from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import aclosing
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import quote

import httpx

from pawgrab_sdk.models import (
    AgentOptions,
    AgentResponse,
    AnswerOptions,
    CrawlJob,
    CrawlOptions,
    CrawlStatus,
    FileParseResponse,
    Logo,
    ParseOptions,
    ParseResponse,
    ScrapeOptions,
    ScrapeResponse,
    SearchOptions,
)
from pawgrab_sdk.types import (
    ActiveCrawlsResponse,
    ActivityFilter,
    ActivityResponse,
    AgentEvent,
    AgentJob,
    AgentJobList,
    AgentJobStatus,
    AgentTrace,
    AnswerResponse,
    BatchScrapeOptions,
    BatchScrapeResponse,
    BrandOptions,
    BrandResponse,
    BrowserSessionClosed,
    BrowserSessionInfo,
    BrowserSessionList,
    BrowserSessionOptions,
    BrowserSessionPage,
    CancelResponse,
    CrawlPreviewResponse,
    CreateKeyResponse,
    DeliveryFilter,
    DeliveryListResponse,
    FileOptions,
    InteractOptions,
    JobErrorsResponse,
    KeyListResponse,
    KeyOptions,
    MapOptions,
    MapResponse,
    MonitorChangeList,
    MonitorDetail,
    MonitorFilter,
    MonitorInfo,
    MonitorListResponse,
    MonitorOptions,
    MonitorRun,
    MonitorRunList,
    MonitorTarget,
    MonitorUpdate,
    PaperOptions,
    PaperResponse,
    ParseFormatsResponse,
    ProductOptions,
    ProductResponse,
    ProfileInfo,
    ProfileList,
    ProfileOptions,
    QueueStatus,
    ReadOptions,
    RelatedPapersOptions,
    RelatedPapersResponse,
    SearchResponse,
    SearchTextOptions,
    SessionInteractResponse,
    SiteList,
    SiteOptions,
    SiteResponse,
    StyleguideOptions,
    StyleguideResponse,
    TestWebhookResponse,
    WebhookDelivery,
)

if TYPE_CHECKING:
    from typing_extensions import Unpack

T = TypeVar("T")
_DEEP_ANSWER_MS = 150_000
_TIMEOUT_MARGIN_S = 30
_RECONNECT_S = 1
_ENDED = ("completed", "failed", "cancelled")


def _body(options: AgentOptions | AnswerOptions | CrawlOptions | ParseOptions | ScrapeOptions | SearchOptions | None, **required: Any) -> dict[str, Any]:
    return {**required, **(options.to_dict() if options else {})}


def _given(**values: Any) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _batch(urls: list[str], formats: list[str] | None, scrape_options: ScrapeOptions | None, options: BatchScrapeOptions) -> dict[str, Any]:
    chosen = {"formats": formats or None, "scrape_options": scrape_options.for_job() if scrape_options else None}
    return {"urls": urls, **_given(**chosen), **options}


def _path(prefix: str, value: str) -> str:
    return f"{prefix}/{quote(value, safe='')}"


def _extract_batch(urls: list[str], strategy: str, prompt: str | None, options: dict[str, Any]) -> dict[str, Any]:
    return {"urls": urls, "strategy": strategy, **options, **_given(prompt=prompt or None)}


def _read(url: str, options: ReadOptions) -> dict[str, Any]:
    path = _path("/r", url if "://" in url else f"https://{url}")
    return {"path": path, "params": _given(**{f"_{key}": value for key, value in options.items()})}


def _idempotent(key: str | None) -> dict[str, str]:
    return {"Idempotency-Key": key} if key else {}


def _upload(file: str | PathLike[str] | bytes, filename: str | None) -> dict[str, tuple[str, bytes]]:
    if isinstance(file, bytes):
        return {"file": (filename or "document", file)}
    path = Path(file)
    return {"file": (filename or path.name, path.read_bytes())}


def _complete_lines(rest: bytearray, chunk: bytes) -> list[str]:
    """Add a chunk to an unfinished line and take out the lines that are now complete."""
    rest += chunk
    if b"\n" not in chunk:
        return []
    *lines, last = rest.split(b"\n")
    rest[:] = last
    return [line.decode() for line in lines]


def _event(fields: dict[str, str], line: str) -> AgentEvent | None:
    """Add a line to the server-sent event being read; a blank line completes it."""
    if line:
        name, _, value = line.partition(": ")
        fields[name] = value
        return None
    event: Any = {"event": fields["event"], "data": json.loads(fields["data"])} if "data" in fields else None
    if event and "id" in fields:
        event["id"] = int(fields["id"])
    fields.clear()
    return event


def _logo(resp: httpx.Response) -> Logo:
    headers = resp.headers
    return Logo(resp.content, headers["content-type"], headers["x-logo-type"], headers["x-logo-source"], headers["x-logo-background"])


class PawgrabError(Exception):
    def __init__(self, status_code: int, message: str, code: str | None = None, details: str | None = None):
        self.status_code = status_code
        self.message = message
        self.code = code
        self.details = details
        super().__init__(f"[{status_code}] {message}")


class PawgrabClient:
    def __init__(self, base_url: str = "http://localhost:8000", api_key: str | None = None, timeout: float = 120.0, tags: Iterable[str] = ()):
        """Connect to a server.

        @param timeout float - seconds to wait for a reply, longer when a request gives the server more time
        @param tags Iterable - labels for this client's requests in the activity log, at most 10
        """
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._tags = ",".join(tags)
        self._client: httpx.AsyncClient | None = None
        self._sync_client: httpx.Client | None = None

    def _headers(self) -> dict[str, str]:
        return {
            **({"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}),
            **({"X-Pawgrab-Tags": self._tags} if self._tags else {}),
        }

    def _settings(self) -> dict[str, Any]:
        return {"base_url": self._base_url, "headers": self._headers(), "timeout": self._timeout}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(**self._settings())
        return self._client

    def _get_sync_client(self) -> httpx.Client:
        if self._sync_client is None:
            self._sync_client = httpx.Client(**self._settings())
        return self._sync_client

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._sync_client:
            self._sync_client.close()
            self._sync_client = None

    def _check(self, resp: httpx.Response) -> httpx.Response:
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise PawgrabError(resp.status_code, resp.text)
            raise PawgrabError(resp.status_code, body.get("error") or resp.text, code=body.get("code"), details=body.get("details"))
        return resp

    def _patience(self, json: dict[str, Any] | None = None, params: dict[str, Any] | None = None, **_: Any) -> float | None:
        """Seconds to wait for a reply: the client's timeout, or longer when the request gives the server more time."""
        given = json or params or {}
        server_ms = max(given.get("timeout") or given.get("_timeout") or 0, (given.get("max_seconds") or 0) * 1000, _DEEP_ANSWER_MS if given.get("depth") == "deep" else 0)
        if not server_ms or self._timeout is None:
            return self._timeout
        return max(self._timeout, server_ms / 1000 + _TIMEOUT_MARGIN_S)

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self._check(await self._get_client().request(method, path, timeout=self._patience(**kwargs), **kwargs))

    def _send_sync(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self._check(self._get_sync_client().request(method, path, timeout=self._patience(**kwargs), **kwargs))

    async def _lines(self, path: str, headers: dict[str, str] | None = None) -> AsyncGenerator[str, None]:
        """The lines of a streamed reply."""
        async with self._get_client().stream("GET", path, headers=headers) as resp:
            if resp.status_code >= 400:
                await resp.aread()
            self._check(resp)
            rest = bytearray()
            async for chunk in resp.aiter_bytes():
                for line in _complete_lines(rest, chunk):
                    yield line
            if rest:
                yield rest.decode()

    def _lines_sync(self, path: str, headers: dict[str, str] | None = None) -> Iterator[str]:
        """The lines of a streamed reply."""
        with self._get_sync_client().stream("GET", path, headers=headers) as resp:
            if resp.status_code >= 400:
                resp.read()
            self._check(resp)
            rest = bytearray()
            for chunk in resp.iter_bytes():
                yield from _complete_lines(rest, chunk)
            if rest:
                yield rest.decode()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        return (await self._send(method, path, **kwargs)).json()

    def _request_sync(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._send_sync(method, path, **kwargs).json()

    async def _poll(self, read: Callable[[], Awaitable[T]], is_done: Callable[[T], bool], name: str, poll_interval: float, timeout: float) -> T:
        """Read a job until it is done."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = await read()
            if is_done(job):
                return job
            await asyncio.sleep(poll_interval)
        raise TimeoutError(f"{name} did not complete within {timeout}s")

    async def scrape(self, url: str, options: ScrapeOptions | None = None) -> ScrapeResponse:
        """Scrape one URL."""
        return ScrapeResponse.from_dict(await self._request("POST", "/scrape", json=_body(options, url=url)))

    def scrape_sync(self, url: str, options: ScrapeOptions | None = None) -> ScrapeResponse:
        """Scrape one URL without asyncio."""
        return ScrapeResponse.from_dict(self._request_sync("POST", "/scrape", json=_body(options, url=url)))

    async def agent(self, prompt: str, options: AgentOptions | None = None) -> AgentResponse:
        """Navigate and search the web until the prompt (and optional JSON schema) is satisfied."""
        return AgentResponse.from_dict(await self._request("POST", "/agent", json=_body(options, prompt=prompt)))

    def agent_sync(self, prompt: str, options: AgentOptions | None = None) -> AgentResponse:
        """Run the agent without asyncio."""
        return AgentResponse.from_dict(self._request_sync("POST", "/agent", json=_body(options, prompt=prompt)))

    async def search(self, query: str, options: SearchOptions | None = None) -> SearchResponse:
        """Search the web, news, papers, developer sources or government sites and scrape the results."""
        return await self._request("POST", "/search", json=_body(options, query=query))

    def search_sync(self, query: str, options: SearchOptions | None = None) -> SearchResponse:
        """Search the web and scrape the results without asyncio."""
        return self._request_sync("POST", "/search", json=_body(options, query=query))

    async def crawl(self, url: str, options: CrawlOptions | None = None, idempotency_key: str | None = None) -> CrawlJob:
        """Start a crawl job.

        @param idempotency_key str - a repeated call with the same key and options returns the first job for a day
        """
        return CrawlJob.from_dict(await self._request("POST", "/crawl", json=_body(options, url=url), headers=_idempotent(idempotency_key)))

    def crawl_sync(self, url: str, options: CrawlOptions | None = None, idempotency_key: str | None = None) -> CrawlJob:
        """Start a crawl job without asyncio."""
        return CrawlJob.from_dict(self._request_sync("POST", "/crawl", json=_body(options, url=url), headers=_idempotent(idempotency_key)))

    async def get_crawl_status(self, job_id: str, page: int = 1, limit: int = 50) -> CrawlStatus:
        """Get a crawl's status and one page of its results."""
        return CrawlStatus.from_dict(await self._request("GET", f"/crawl/{job_id}", params={"page": page, "limit": limit}))

    def get_crawl_status_sync(self, job_id: str, page: int = 1, limit: int = 50) -> CrawlStatus:
        """Get a crawl's status and one page of its results without asyncio."""
        return CrawlStatus.from_dict(self._request_sync("GET", f"/crawl/{job_id}", params={"page": page, "limit": limit}))

    async def wait_for_crawl(self, job_id: str, poll_interval: float = 2.0, timeout: float = 600.0) -> CrawlStatus:
        """Poll until the crawl finishes, then return it with every page of results."""
        status = await self._poll(lambda: self.get_crawl_status(job_id), lambda job: job.status in _ENDED, f"Crawl {job_id}", poll_interval, timeout)
        page = status
        while page.raw.get("has_next"):
            page = await self.get_crawl_status(job_id, page=page.raw["page"] + 1)
            status.results.extend(page.results)
        return status

    async def cancel_crawl(self, job_id: str) -> CancelResponse:
        """Ask a running crawl to stop."""
        return await self._request("DELETE", f"/crawl/{job_id}")

    def cancel_crawl_sync(self, job_id: str) -> CancelResponse:
        """Ask a running crawl to stop without asyncio."""
        return self._request_sync("DELETE", f"/crawl/{job_id}")

    async def batch_scrape(
        self,
        urls: list[str],
        formats: list[str] | None = None,
        scrape_options: ScrapeOptions | None = None,
        idempotency_key: str | None = None,
        **options: Unpack[BatchScrapeOptions],
    ) -> BatchScrapeResponse:
        """Start a batch scrape job.

        @param scrape_options ScrapeOptions - applied to every page
        """
        return await self._request("POST", "/batch/scrape", json=_batch(urls, formats, scrape_options, options), headers=_idempotent(idempotency_key))

    def batch_scrape_sync(
        self,
        urls: list[str],
        formats: list[str] | None = None,
        scrape_options: ScrapeOptions | None = None,
        idempotency_key: str | None = None,
        **options: Unpack[BatchScrapeOptions],
    ) -> BatchScrapeResponse:
        """Start a batch scrape job without asyncio."""
        return self._request_sync("POST", "/batch/scrape", json=_batch(urls, formats, scrape_options, options), headers=_idempotent(idempotency_key))

    async def batch_extract(self, urls: list[str], prompt: str | None = None, strategy: str = "llm", idempotency_key: str | None = None, **options: Any) -> dict:
        """Start a batch extract job; poll it with get_batch_extract_status.

        @param strategy str - llm (needs prompt), css (selectors), xpath (xpath_queries) or regex (patterns)
        @param options Any - other fields of POST /batch/extract
        """
        return await self._request("POST", "/batch/extract", json=_extract_batch(urls, strategy, prompt, options), headers=_idempotent(idempotency_key))

    def batch_extract_sync(self, urls: list[str], prompt: str | None = None, strategy: str = "llm", idempotency_key: str | None = None, **options: Any) -> dict:
        """Start a batch extract job without asyncio."""
        return self._request_sync("POST", "/batch/extract", json=_extract_batch(urls, strategy, prompt, options), headers=_idempotent(idempotency_key))

    async def get_batch_status(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch scrape's status and one page of its results."""
        return await self._request("GET", f"/batch/{job_id}", params={"page": page, "limit": limit})

    def get_batch_status_sync(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch scrape's status and one page of its results without asyncio."""
        return self._request_sync("GET", f"/batch/{job_id}", params={"page": page, "limit": limit})

    async def get_batch_extract_status(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch extraction's status and one page of its results."""
        return await self._request("GET", f"/batch/extract/{job_id}", params={"page": page, "limit": limit})

    def get_batch_extract_status_sync(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch extraction's status and one page of its results without asyncio."""
        return self._request_sync("GET", f"/batch/extract/{job_id}", params={"page": page, "limit": limit})

    async def cancel_batch(self, job_id: str) -> CancelResponse:
        """Ask a running batch scrape to stop; finished results are kept."""
        return await self._request("DELETE", f"/batch/{job_id}")

    def cancel_batch_sync(self, job_id: str) -> CancelResponse:
        """Ask a running batch scrape to stop without asyncio."""
        return self._request_sync("DELETE", f"/batch/{job_id}")

    async def cancel_batch_extract(self, job_id: str) -> CancelResponse:
        """Ask a running batch extraction to stop; finished results are kept."""
        return await self._request("DELETE", f"/batch/extract/{job_id}")

    def cancel_batch_extract_sync(self, job_id: str) -> CancelResponse:
        """Ask a running batch extraction to stop without asyncio."""
        return self._request_sync("DELETE", f"/batch/extract/{job_id}")

    async def create_session(self, ttl: int = 3600, cookies: dict | None = None) -> str:
        """Create a persistent session.

        @param ttl int - lifetime in seconds
        @return str - session ID
        """
        return (await self._request("POST", "/session", json={"ttl": ttl, **_given(cookies=cookies or None)}))["session_id"]

    async def get_session(self, session_id: str) -> dict:
        """Get a session."""
        return await self._request("GET", f"/session/{session_id}")

    async def delete_session(self, session_id: str) -> dict:
        """Delete a session."""
        return await self._request("DELETE", f"/session/{session_id}")

    async def create_schedule(self, url: str, cron: str, **kwargs) -> dict:
        """Create a scheduled crawl.

        @param kwargs Any - other fields of POST /schedule
        """
        return await self._request("POST", "/schedule", json={"url": url, "cron": cron, **kwargs})

    async def list_schedules(self) -> dict:
        """List the scheduled crawls."""
        return await self._request("GET", "/schedules")

    async def delete_schedule(self, schedule_id: str) -> dict:
        """Delete a scheduled crawl."""
        return await self._request("DELETE", f"/schedule/{schedule_id}")

    async def health(self) -> dict:
        """Get the health report, also when the server is unhealthy."""
        resp = await self._get_client().get("/health")
        if resp.status_code == 503 and resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()
        return self._check(resp).json()

    async def metrics(self) -> dict:
        """Get the server's metrics."""
        return await self._request("GET", "/metrics.json")

    async def map(self, url: str, **options: Unpack[MapOptions]) -> MapResponse:
        """Discover the URLs of a site."""
        return await self._request("POST", "/map", json={"url": url, **options})

    def map_sync(self, url: str, **options: Unpack[MapOptions]) -> MapResponse:
        """Discover the URLs of a site without asyncio."""
        return self._request_sync("POST", "/map", json={"url": url, **options})

    async def parse(self, html: str, options: ParseOptions | None = None) -> ParseResponse:
        """Extract content from raw HTML without fetching."""
        return ParseResponse.from_dict(await self._request("POST", "/parse", json=_body(options, html=html)))

    def parse_sync(self, html: str, options: ParseOptions | None = None) -> ParseResponse:
        """Extract content from raw HTML without fetching or asyncio."""
        return ParseResponse.from_dict(self._request_sync("POST", "/parse", json=_body(options, html=html)))

    async def answer(self, question: str, options: AnswerOptions | None = None) -> AnswerResponse:
        """Search the web and answer a question with numbered citations."""
        return await self._request("POST", "/answer", json=_body(options, question=question))

    def answer_sync(self, question: str, options: AnswerOptions | None = None) -> AnswerResponse:
        """Search the web and answer a question with numbered citations without asyncio."""
        return self._request_sync("POST", "/answer", json=_body(options, question=question))

    async def brand(self, domain: str | None = None, **options: Unpack[BrandOptions]) -> BrandResponse:
        """Read a brand's name, logos, colors, fonts and contact details from its website.

        @param domain str - give either this, or url or email in options
        """
        return await self._request("POST", "/brand", json={"domain": domain, **options})

    def brand_sync(self, domain: str | None = None, **options: Unpack[BrandOptions]) -> BrandResponse:
        """Read a brand's name, logos, colors, fonts and contact details from its website without asyncio."""
        return self._request_sync("POST", "/brand", json={"domain": domain, **options})

    async def styleguide(self, domain: str | None = None, **options: Unpack[StyleguideOptions]) -> StyleguideResponse:
        """Read a page's typography, colors, spacing and component styles.

        @param domain str - give either this, or url in options
        """
        return await self._request("POST", "/styleguide", json={"domain": domain, **options})

    def styleguide_sync(self, domain: str | None = None, **options: Unpack[StyleguideOptions]) -> StyleguideResponse:
        """Read a page's typography, colors, spacing and component styles without asyncio."""
        return self._request_sync("POST", "/styleguide", json={"domain": domain, **options})

    async def logo(self, domain: str, type: Literal["logo", "icon"] | None = None, background: Literal["light", "dark"] = "light") -> Logo:
        """Download the image that best represents a domain."""
        return _logo(await self._send("GET", _path("/logo", domain), params=_given(type=type, background=background)))

    def logo_sync(self, domain: str, type: Literal["logo", "icon"] | None = None, background: Literal["light", "dark"] = "light") -> Logo:
        """Download the image that best represents a domain without asyncio."""
        return _logo(self._send_sync("GET", _path("/logo", domain), params=_given(type=type, background=background)))

    async def product(self, url: str, **options: Unpack[ProductOptions]) -> ProductResponse:
        """Read a product page's price, stock, rating, images and variants."""
        return await self._request("POST", "/product", json={"url": url, **options})

    def product_sync(self, url: str, **options: Unpack[ProductOptions]) -> ProductResponse:
        """Read a product page's price, stock, rating, images and variants without asyncio."""
        return self._request_sync("POST", "/product", json={"url": url, **options})

    async def list_sites(self) -> SiteList:
        """List the sites that have a structured parser."""
        return await self._request("GET", "/extract/sites")

    def list_sites_sync(self) -> SiteList:
        """List the sites that have a structured parser without asyncio."""
        return self._request_sync("GET", "/extract/sites")

    async def extract_site(self, url: str, **options: Unpack[SiteOptions]) -> SiteResponse:
        """Read a page of a supported site as structured fields."""
        return await self._request("POST", "/extract/site", json={"url": url, **options})

    def extract_site_sync(self, url: str, **options: Unpack[SiteOptions]) -> SiteResponse:
        """Read a page of a supported site as structured fields without asyncio."""
        return self._request_sync("POST", "/extract/site", json={"url": url, **options})

    async def paper(self, id: str, **options: Unpack[PaperOptions]) -> PaperResponse:
        """Look up a research paper, or search inside it with query.

        @param id str - arxiv:, doi:, pmid:, pmcid: or openalex: followed by the number, or a link to the paper
        """
        return await self._request("GET", "/papers", params=_given(id=id, **options))

    def paper_sync(self, id: str, **options: Unpack[PaperOptions]) -> PaperResponse:
        """Look up a research paper without asyncio."""
        return self._request_sync("GET", "/papers", params=_given(id=id, **options))

    async def related_papers(self, id: str, **options: Unpack[RelatedPapersOptions]) -> RelatedPapersResponse:
        """Find papers similar to a paper, citing it or cited by it."""
        return await self._request("GET", "/papers/related", params=_given(id=id, **options))

    def related_papers_sync(self, id: str, **options: Unpack[RelatedPapersOptions]) -> RelatedPapersResponse:
        """Find related papers without asyncio."""
        return self._request_sync("GET", "/papers/related", params=_given(id=id, **options))

    async def create_monitor(self, name: str, target: MonitorTarget, idempotency_key: str | None = None, **options: Unpack[MonitorOptions]) -> MonitorInfo:
        """Watch a page, a sitemap, extracted fields or a web search; the first run stores the baseline."""
        return await self._request("POST", "/monitors", json={"name": name, "target": target, **options}, headers=_idempotent(idempotency_key))

    def create_monitor_sync(self, name: str, target: MonitorTarget, idempotency_key: str | None = None, **options: Unpack[MonitorOptions]) -> MonitorInfo:
        """Create a monitor without asyncio."""
        return self._request_sync("POST", "/monitors", json={"name": name, "target": target, **options}, headers=_idempotent(idempotency_key))

    async def list_monitors(self, **options: Unpack[MonitorFilter]) -> MonitorListResponse:
        """List the monitors, newest first."""
        return await self._request("GET", "/monitors", params=_given(**options))

    def list_monitors_sync(self, **options: Unpack[MonitorFilter]) -> MonitorListResponse:
        """List the monitors without asyncio."""
        return self._request_sync("GET", "/monitors", params=_given(**options))

    async def get_monitor(self, monitor_id: str, include_snapshot: bool = False) -> MonitorDetail:
        """Get a monitor."""
        return await self._request("GET", f"/monitors/{monitor_id}", params={"include_snapshot": include_snapshot})

    def get_monitor_sync(self, monitor_id: str, include_snapshot: bool = False) -> MonitorDetail:
        """Get a monitor without asyncio."""
        return self._request_sync("GET", f"/monitors/{monitor_id}", params={"include_snapshot": include_snapshot})

    async def update_monitor(self, monitor_id: str, **changes: Unpack[MonitorUpdate]) -> MonitorInfo:
        """Change, pause or resume a monitor.

        @param changes Any - fields to change; None removes goal or webhook_url
        """
        return await self._request("PATCH", f"/monitors/{monitor_id}", json=changes)

    def update_monitor_sync(self, monitor_id: str, **changes: Unpack[MonitorUpdate]) -> MonitorInfo:
        """Change, pause or resume a monitor without asyncio."""
        return self._request_sync("PATCH", f"/monitors/{monitor_id}", json=changes)

    async def delete_monitor(self, monitor_id: str) -> dict:
        """Delete a monitor with its history."""
        return await self._request("DELETE", f"/monitors/{monitor_id}")

    def delete_monitor_sync(self, monitor_id: str) -> dict:
        """Delete a monitor with its history without asyncio."""
        return self._request_sync("DELETE", f"/monitors/{monitor_id}")

    async def run_monitor(self, monitor_id: str) -> MonitorRun:
        """Run a monitor now, or get the run that is not finished yet."""
        return await self._request("POST", f"/monitors/{monitor_id}/run")

    def run_monitor_sync(self, monitor_id: str) -> MonitorRun:
        """Run a monitor now without asyncio."""
        return self._request_sync("POST", f"/monitors/{monitor_id}/run")

    async def list_monitor_runs(self, monitor_id: str, page: int = 1, limit: int = 25) -> MonitorRunList:
        """List a monitor's latest runs, newest first."""
        return await self._request("GET", f"/monitors/{monitor_id}/runs", params={"page": page, "limit": limit})

    def list_monitor_runs_sync(self, monitor_id: str, page: int = 1, limit: int = 25) -> MonitorRunList:
        """List a monitor's latest runs without asyncio."""
        return self._request_sync("GET", f"/monitors/{monitor_id}/runs", params={"page": page, "limit": limit})

    async def get_monitor_run(self, monitor_id: str, run_id: str) -> MonitorRun:
        """Get one run of a monitor."""
        return await self._request("GET", f"/monitors/{monitor_id}/runs/{run_id}")

    def get_monitor_run_sync(self, monitor_id: str, run_id: str) -> MonitorRun:
        """Get one run of a monitor without asyncio."""
        return self._request_sync("GET", f"/monitors/{monitor_id}/runs/{run_id}")

    async def list_monitor_changes(self, monitor_id: str, page: int = 1, limit: int = 25) -> MonitorChangeList:
        """List a monitor's latest changes with their diffs, newest first."""
        return await self._request("GET", f"/monitors/{monitor_id}/changes", params={"page": page, "limit": limit})

    def list_monitor_changes_sync(self, monitor_id: str, page: int = 1, limit: int = 25) -> MonitorChangeList:
        """List a monitor's latest changes without asyncio."""
        return self._request_sync("GET", f"/monitors/{monitor_id}/changes", params={"page": page, "limit": limit})

    async def wait_for_monitor_run(self, monitor_id: str, run_id: str, poll_interval: float = 2.0, timeout: float = 600.0) -> MonitorRun:
        """Poll until a monitor run finishes; its change_id is set when it found a change."""
        return await self._poll(
            lambda: self.get_monitor_run(monitor_id, run_id), lambda run: run["status"] not in ("queued", "running"), f"Monitor run {run_id}", poll_interval, timeout
        )

    async def preview_crawl(self, url: str, prompt: str) -> CrawlPreviewResponse:
        """Show the crawl settings a prompt would produce, without crawling."""
        return await self._request("POST", "/crawl/preview", json={"url": url, "prompt": prompt})

    def preview_crawl_sync(self, url: str, prompt: str) -> CrawlPreviewResponse:
        """Show the crawl settings a prompt would produce without asyncio."""
        return self._request_sync("POST", "/crawl/preview", json={"url": url, "prompt": prompt})

    async def list_active_crawls(self, limit: int = 50) -> ActiveCrawlsResponse:
        """List the crawls that are queued or running, newest first."""
        return await self._request("GET", "/crawl/active", params={"limit": limit})

    def list_active_crawls_sync(self, limit: int = 50) -> ActiveCrawlsResponse:
        """List the crawls that are queued or running without asyncio."""
        return self._request_sync("GET", "/crawl/active", params={"limit": limit})

    async def get_crawl_errors(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the pages of a crawl that failed or were refused."""
        return await self._request("GET", f"/crawl/{job_id}/errors", params={"page": page, "limit": limit})

    def get_crawl_errors_sync(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the pages of a crawl that failed or were refused without asyncio."""
        return self._request_sync("GET", f"/crawl/{job_id}/errors", params={"page": page, "limit": limit})

    async def download_crawl(self, job_id: str) -> AsyncIterator[dict]:
        """Stream every result stored so far, one page at a time."""
        async for line in self._lines(f"/crawl/{job_id}/download"):
            yield json.loads(line)

    def download_crawl_sync(self, job_id: str) -> Iterator[dict]:
        """Stream every result stored so far, one page at a time, without asyncio."""
        yield from map(json.loads, self._lines_sync(f"/crawl/{job_id}/download"))

    async def get_batch_errors(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the URLs of a batch scrape that failed or were skipped as invalid."""
        return await self._request("GET", f"/batch/{job_id}/errors", params={"page": page, "limit": limit})

    def get_batch_errors_sync(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the URLs of a batch scrape that failed or were skipped as invalid without asyncio."""
        return self._request_sync("GET", f"/batch/{job_id}/errors", params={"page": page, "limit": limit})

    async def download_batch(self, job_id: str) -> AsyncIterator[dict]:
        """Stream every result stored so far, one URL at a time."""
        async for line in self._lines(f"/batch/{job_id}/download"):
            yield json.loads(line)

    def download_batch_sync(self, job_id: str) -> Iterator[dict]:
        """Stream every result stored so far, one URL at a time, without asyncio."""
        yield from map(json.loads, self._lines_sync(f"/batch/{job_id}/download"))

    async def get_batch_extract_errors(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the URLs of a batch extraction that failed."""
        return await self._request("GET", f"/batch/extract/{job_id}/errors", params={"page": page, "limit": limit})

    def get_batch_extract_errors_sync(self, job_id: str, page: int = 1, limit: int = 100) -> JobErrorsResponse:
        """List the URLs of a batch extraction that failed without asyncio."""
        return self._request_sync("GET", f"/batch/extract/{job_id}/errors", params={"page": page, "limit": limit})

    async def download_batch_extract(self, job_id: str) -> AsyncIterator[dict]:
        """Stream every result stored so far, one URL at a time."""
        async for line in self._lines(f"/batch/extract/{job_id}/download"):
            yield json.loads(line)

    def download_batch_extract_sync(self, job_id: str) -> Iterator[dict]:
        """Stream every result stored so far, one URL at a time, without asyncio."""
        yield from map(json.loads, self._lines_sync(f"/batch/extract/{job_id}/download"))

    async def parse_file(self, file: str | PathLike[str] | bytes, filename: str | None = None, **options: Unpack[FileOptions]) -> FileParseResponse:
        """Convert a document such as a PDF, Office file, e-book, e-mail or image.

        @param file Any - path of the document, or its content
        @param filename str - name sent to the server; needed with content for formats told apart by name, such as CSV and Markdown
        """
        upload = await asyncio.to_thread(_upload, file, filename)
        return FileParseResponse.from_dict(await self._request("POST", "/parse/file", files=upload, data=_given(**options)))

    def parse_file_sync(self, file: str | PathLike[str] | bytes, filename: str | None = None, **options: Unpack[FileOptions]) -> FileParseResponse:
        """Convert a document such as a PDF, Office file, e-book, e-mail or image without asyncio."""
        return FileParseResponse.from_dict(self._request_sync("POST", "/parse/file", files=_upload(file, filename), data=_given(**options)))

    async def parse_formats(self) -> ParseFormatsResponse:
        """List the document formats the server can convert, its OCR engines and its limits."""
        return await self._request("GET", "/parse/formats")

    def parse_formats_sync(self) -> ParseFormatsResponse:
        """List the document formats the server can convert without asyncio."""
        return self._request_sync("GET", "/parse/formats")

    async def start_agent_job(self, prompt: str, options: AgentOptions | None = None, webhook_url: str | None = None, idempotency_key: str | None = None) -> AgentJob:
        """Queue a run of the agent; wait_for_agent_job returns its result."""
        return await self._request("POST", "/agent/jobs", json=_body(options, prompt=prompt, **_given(webhook_url=webhook_url)), headers=_idempotent(idempotency_key))

    def start_agent_job_sync(self, prompt: str, options: AgentOptions | None = None, webhook_url: str | None = None, idempotency_key: str | None = None) -> AgentJob:
        """Queue a run of the agent without asyncio."""
        return self._request_sync("POST", "/agent/jobs", json=_body(options, prompt=prompt, **_given(webhook_url=webhook_url)), headers=_idempotent(idempotency_key))

    async def list_agent_jobs(self, page: int = 1, limit: int = 50) -> AgentJobList:
        """List the agent jobs, newest first."""
        return await self._request("GET", "/agent/jobs", params={"page": page, "limit": limit})

    def list_agent_jobs_sync(self, page: int = 1, limit: int = 50) -> AgentJobList:
        """List the agent jobs without asyncio."""
        return self._request_sync("GET", "/agent/jobs", params={"page": page, "limit": limit})

    async def get_agent_job(self, job_id: str) -> AgentJobStatus:
        """Get an agent job's status and, once it has ended, its result."""
        return await self._request("GET", f"/agent/jobs/{job_id}")

    def get_agent_job_sync(self, job_id: str) -> AgentJobStatus:
        """Get an agent job's status and result without asyncio."""
        return self._request_sync("GET", f"/agent/jobs/{job_id}")

    async def get_agent_job_trace(self, job_id: str, page: int = 1, limit: int = 50) -> AgentTrace:
        """Get the steps an agent job has taken so far."""
        return await self._request("GET", f"/agent/jobs/{job_id}/trace", params={"page": page, "limit": limit})

    def get_agent_job_trace_sync(self, job_id: str, page: int = 1, limit: int = 50) -> AgentTrace:
        """Get the steps an agent job has taken so far without asyncio."""
        return self._request_sync("GET", f"/agent/jobs/{job_id}/trace", params={"page": page, "limit": limit})

    async def agent_job_events(self, job_id: str, last_event_id: int = 0) -> AsyncIterator[AgentEvent]:
        """Stream an agent job's steps as they end, then its outcome.

        @param last_event_id int - id of the last step already seen; 0 starts at the first one
        """
        while True:
            fields: dict[str, str] = {}
            async with aclosing(self._lines(f"/agent/jobs/{job_id}/events", {"Last-Event-ID": str(last_event_id)})) as lines:
                async for line in lines:
                    if event := _event(fields, line):
                        yield event
                        if event["event"] != "step":
                            return
                        last_event_id = event["id"]
            await asyncio.sleep(_RECONNECT_S)

    def agent_job_events_sync(self, job_id: str, last_event_id: int = 0) -> Iterator[AgentEvent]:
        """Stream an agent job's steps as they end, then its outcome, without asyncio."""
        while True:
            fields: dict[str, str] = {}
            for line in self._lines_sync(f"/agent/jobs/{job_id}/events", {"Last-Event-ID": str(last_event_id)}):
                if event := _event(fields, line):
                    yield event
                    if event["event"] != "step":
                        return
                    last_event_id = event["id"]
            time.sleep(_RECONNECT_S)

    async def cancel_agent_job(self, job_id: str) -> CancelResponse:
        """Cancel a queued or running agent job; its steps stay readable."""
        return await self._request("DELETE", f"/agent/jobs/{job_id}")

    def cancel_agent_job_sync(self, job_id: str) -> CancelResponse:
        """Cancel a queued or running agent job without asyncio."""
        return self._request_sync("DELETE", f"/agent/jobs/{job_id}")

    async def wait_for_agent_job(self, job_id: str, poll_interval: float = 2.0, timeout: float = 600.0) -> AgentJobStatus:
        """Poll until an agent job ends, then return it with its result."""
        return await self._poll(lambda: self.get_agent_job(job_id), lambda job: job["status"] in _ENDED, f"Agent job {job_id}", poll_interval, timeout)

    async def create_browser_session(self, **options: Unpack[BrowserSessionOptions]) -> BrowserSessionPage:
        """Open a browser session, on a page or blank, optionally with a saved profile."""
        return await self._request("POST", "/browser/sessions", json=options)

    def create_browser_session_sync(self, **options: Unpack[BrowserSessionOptions]) -> BrowserSessionPage:
        """Open a browser session without asyncio."""
        return self._request_sync("POST", "/browser/sessions", json=options)

    async def list_browser_sessions(self) -> BrowserSessionList:
        """List the open browser sessions, newest first."""
        return await self._request("GET", "/browser/sessions")

    def list_browser_sessions_sync(self) -> BrowserSessionList:
        """List the open browser sessions without asyncio."""
        return self._request_sync("GET", "/browser/sessions")

    async def get_browser_session(self, session_id: str) -> BrowserSessionInfo:
        """Get a browser session's current URL and expiry without extending its idle time."""
        return await self._request("GET", _path("/browser/sessions", session_id))

    def get_browser_session_sync(self, session_id: str) -> BrowserSessionInfo:
        """Get a browser session's current URL and expiry without asyncio."""
        return self._request_sync("GET", _path("/browser/sessions", session_id))

    async def interact_browser_session(self, session_id: str, **options: Unpack[InteractOptions]) -> SessionInteractResponse:
        """Drive a browser session and return the page as it is afterwards.

        @param options Any - url to open first, then actions, or mode="ai" with a prompt
        """
        return await self._request("POST", _path("/browser/sessions", session_id) + "/interact", json=options)

    def interact_browser_session_sync(self, session_id: str, **options: Unpack[InteractOptions]) -> SessionInteractResponse:
        """Drive a browser session and return the page as it is afterwards without asyncio."""
        return self._request_sync("POST", _path("/browser/sessions", session_id) + "/interact", json=options)

    async def screenshot_browser_session(self, session_id: str) -> bytes:
        """Get a PNG screenshot of a browser session's page."""
        return (await self._send("GET", _path("/browser/sessions", session_id) + "/screenshot")).content

    def screenshot_browser_session_sync(self, session_id: str) -> bytes:
        """Get a PNG screenshot of a browser session's page without asyncio."""
        return self._send_sync("GET", _path("/browser/sessions", session_id) + "/screenshot").content

    async def delete_browser_session(self, session_id: str) -> BrowserSessionClosed:
        """End a browser session, saving its profile if it was opened with save_profile."""
        return await self._request("DELETE", _path("/browser/sessions", session_id))

    def delete_browser_session_sync(self, session_id: str) -> BrowserSessionClosed:
        """End a browser session without asyncio."""
        return self._request_sync("DELETE", _path("/browser/sessions", session_id))

    async def list_profiles(self, page: int = 1, limit: int = 50) -> ProfileList:
        """List the saved browser profiles, latest saved first."""
        return await self._request("GET", "/browser/profiles", params={"page": page, "limit": limit})

    def list_profiles_sync(self, page: int = 1, limit: int = 50) -> ProfileList:
        """List the saved browser profiles without asyncio."""
        return self._request_sync("GET", "/browser/profiles", params={"page": page, "limit": limit})

    async def save_profile(self, name: str, **options: Unpack[ProfileOptions]) -> ProfileInfo:
        """Create or replace a browser profile from cookies and local storage."""
        return await self._request("PUT", _path("/browser/profiles", name), json=options)

    def save_profile_sync(self, name: str, **options: Unpack[ProfileOptions]) -> ProfileInfo:
        """Create or replace a browser profile from cookies and local storage without asyncio."""
        return self._request_sync("PUT", _path("/browser/profiles", name), json=options)

    async def get_profile(self, name: str) -> ProfileInfo:
        """Get a browser profile's sites, counts and save time; its secrets are never returned."""
        return await self._request("GET", _path("/browser/profiles", name))

    def get_profile_sync(self, name: str) -> ProfileInfo:
        """Get a browser profile's metadata without asyncio."""
        return self._request_sync("GET", _path("/browser/profiles", name))

    async def delete_profile(self, name: str) -> dict:
        """Delete a browser profile with its cookies and storage."""
        return await self._request("DELETE", _path("/browser/profiles", name))

    def delete_profile_sync(self, name: str) -> dict:
        """Delete a browser profile with its cookies and storage without asyncio."""
        return self._request_sync("DELETE", _path("/browser/profiles", name))

    async def create_key(self, name: str, **options: Unpack[KeyOptions]) -> CreateKeyResponse:
        """Create an API key; needs the admin key. The new key is returned only here."""
        return await self._request("POST", "/keys", json={"name": name, **options})

    def create_key_sync(self, name: str, **options: Unpack[KeyOptions]) -> CreateKeyResponse:
        """Create an API key without asyncio."""
        return self._request_sync("POST", "/keys", json={"name": name, **options})

    async def list_keys(self) -> KeyListResponse:
        """List the API keys, newest first, and the scopes a key can have; needs the admin key."""
        return await self._request("GET", "/keys")

    def list_keys_sync(self) -> KeyListResponse:
        """List the API keys without asyncio."""
        return self._request_sync("GET", "/keys")

    async def revoke_key(self, key_id: str) -> dict:
        """Revoke an API key and cancel its running jobs; needs the admin key."""
        return await self._request("DELETE", _path("/keys", key_id))

    def revoke_key_sync(self, key_id: str) -> dict:
        """Revoke an API key and cancel its running jobs without asyncio."""
        return self._request_sync("DELETE", _path("/keys", key_id))

    async def list_activity(self, **options: Unpack[ActivityFilter]) -> ActivityResponse:
        """List recent requests to the server, newest first."""
        return await self._request("GET", "/activity", params=_given(**options))

    def list_activity_sync(self, **options: Unpack[ActivityFilter]) -> ActivityResponse:
        """List recent requests to the server without asyncio."""
        return self._request_sync("GET", "/activity", params=_given(**options))

    async def queue_status(self) -> QueueStatus:
        """Get whether a worker is running and how many jobs are in each status."""
        return await self._request("GET", "/queue/status")

    def queue_status_sync(self) -> QueueStatus:
        """Get whether a worker is running and how many jobs are in each status without asyncio."""
        return self._request_sync("GET", "/queue/status")

    async def list_webhook_deliveries(self, **options: Unpack[DeliveryFilter]) -> DeliveryListResponse:
        """List the webhook deliveries of the last seven days, newest first."""
        return await self._request("GET", "/webhooks/deliveries", params=_given(**options))

    def list_webhook_deliveries_sync(self, **options: Unpack[DeliveryFilter]) -> DeliveryListResponse:
        """List the webhook deliveries of the last seven days without asyncio."""
        return self._request_sync("GET", "/webhooks/deliveries", params=_given(**options))

    async def get_webhook_delivery(self, delivery_id: str) -> WebhookDelivery:
        """Get a webhook delivery with its payload and attempts."""
        return await self._request("GET", _path("/webhooks/deliveries", delivery_id))

    def get_webhook_delivery_sync(self, delivery_id: str) -> WebhookDelivery:
        """Get a webhook delivery with its payload and attempts without asyncio."""
        return self._request_sync("GET", _path("/webhooks/deliveries", delivery_id))

    async def redeliver_webhook(self, delivery_id: str) -> WebhookDelivery:
        """Send a webhook delivery again now, with the same payload and id."""
        return await self._request("POST", _path("/webhooks/deliveries", delivery_id) + "/redeliver")

    def redeliver_webhook_sync(self, delivery_id: str) -> WebhookDelivery:
        """Send a webhook delivery again now without asyncio."""
        return self._request_sync("POST", _path("/webhooks/deliveries", delivery_id) + "/redeliver")

    async def test_webhook(self, url: str) -> TestWebhookResponse:
        """Send a sample payload to a URL and report what the receiver answered."""
        return await self._request("POST", "/webhooks/test", json={"url": url})

    def test_webhook_sync(self, url: str) -> TestWebhookResponse:
        """Send a sample payload to a URL and report what the receiver answered without asyncio."""
        return self._request_sync("POST", "/webhooks/test", json={"url": url})

    async def read(self, url: str, **options: Unpack[ReadOptions]) -> str:
        """Read a page as Markdown, HTML or plain text."""
        return (await self._send("GET", **_read(url, options))).text

    def read_sync(self, url: str, **options: Unpack[ReadOptions]) -> str:
        """Read a page as text without asyncio."""
        return self._send_sync("GET", **_read(url, options)).text

    async def search_text(self, query: str, **options: Unpack[SearchTextOptions]) -> str:
        """Search the web and return the results as one Markdown text.

        @param options Any - read=True adds the Markdown of each result page
        """
        return (await self._send("GET", _path("/s", query), params=_given(**options))).text

    def search_text_sync(self, query: str, **options: Unpack[SearchTextOptions]) -> str:
        """Search the web and return the results as one Markdown text without asyncio."""
        return self._send_sync("GET", _path("/s", query), params=_given(**options)).text
