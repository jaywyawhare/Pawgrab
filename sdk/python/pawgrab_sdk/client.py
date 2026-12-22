from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from pawgrab_sdk.models import (
    AgentOptions,
    AgentResponse,
    CrawlJob,
    CrawlOptions,
    CrawlStatus,
    ScrapeOptions,
    ScrapeResponse,
    SearchOptions,
)


def _body(options: AgentOptions | CrawlOptions | ScrapeOptions | SearchOptions | None, **required: str) -> dict[str, Any]:
    return {**required, **(options.to_dict() if options else {})}


class PawgrabError(Exception):
    def __init__(self, status_code: int, message: str, code: str | None = None, details: str | None = None):
        self.status_code = status_code
        self.message = message
        self.code = code
        self.details = details
        super().__init__(f"[{status_code}] {message}")


class PawgrabClient:
    def __init__(self, base_url: str = "http://localhost:8000", api_key: str | None = None, timeout: float = 120.0):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._sync_client: httpx.Client | None = None

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            h["Authorization"] = f"Bearer {self._api_key}"
        return h

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers=self._headers(),
                timeout=self._timeout,
            )
        return self._client

    def _get_sync_client(self) -> httpx.Client:
        if self._sync_client is None:
            self._sync_client = httpx.Client(
                base_url=self._base_url,
                headers=self._headers(),
                timeout=self._timeout,
            )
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

    def _check(self, resp: httpx.Response) -> dict:
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise PawgrabError(resp.status_code, resp.text)
            raise PawgrabError(resp.status_code, body.get("error") or resp.text, code=body.get("code"), details=body.get("details"))
        return resp.json()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        client = await self._get_client()
        return self._check(await client.request(method, path, **kwargs))

    def _request_sync(self, method: str, path: str, **kwargs: Any) -> dict:
        return self._check(self._get_sync_client().request(method, path, **kwargs))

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

    async def search(self, query: str, options: SearchOptions | None = None) -> dict:
        """Search the web and scrape the results."""
        return await self._request("POST", "/search", json=_body(options, query=query))

    def search_sync(self, query: str, options: SearchOptions | None = None) -> dict:
        """Search the web and scrape the results without asyncio."""
        return self._request_sync("POST", "/search", json=_body(options, query=query))

    async def crawl(self, url: str, options: CrawlOptions | None = None) -> CrawlJob:
        """Start a crawl job."""
        return CrawlJob.from_dict(await self._request("POST", "/crawl", json=_body(options, url=url)))

    def crawl_sync(self, url: str, options: CrawlOptions | None = None) -> CrawlJob:
        """Start a crawl job without asyncio."""
        return CrawlJob.from_dict(self._request_sync("POST", "/crawl", json=_body(options, url=url)))

    async def get_crawl_status(self, job_id: str, page: int = 1, limit: int = 50) -> CrawlStatus:
        """Get a crawl's status and one page of its results."""
        return CrawlStatus.from_dict(await self._request("GET", f"/crawl/{job_id}", params={"page": page, "limit": limit}))

    async def wait_for_crawl(self, job_id: str, poll_interval: float = 2.0, timeout: float = 600.0) -> CrawlStatus:
        """Poll until the crawl finishes, then return it with every page of results."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = await self.get_crawl_status(job_id)
            if status.status in ("completed", "failed", "cancelled"):
                page = status
                while page.raw.get("has_next"):
                    page = await self.get_crawl_status(job_id, page=page.raw["page"] + 1)
                    status.results.extend(page.results)
                return status
            await asyncio.sleep(poll_interval)
        raise TimeoutError(f"Crawl {job_id} did not complete within {timeout}s")

    async def cancel_crawl(self, job_id: str) -> dict:
        """Ask a running crawl to stop."""
        return await self._request("DELETE", f"/crawl/{job_id}")

    async def batch_scrape(self, urls: list[str], formats: list[str] | None = None) -> dict:
        """Start a batch scrape job."""
        body: dict[str, Any] = {"urls": urls}
        if formats:
            body["formats"] = formats
        return await self._request("POST", "/batch/scrape", json=body)

    async def batch_extract(self, urls: list[str], prompt: str | None = None, strategy: str = "llm", **options: Any) -> dict:
        """Start a batch extract job; poll it with get_batch_extract_status.

        @param strategy str - llm (needs prompt), css (selectors), xpath (xpath_queries) or regex (patterns)
        @param options Any - other fields of POST /batch/extract
        """
        body: dict[str, Any] = {"urls": urls, "strategy": strategy, **options}
        if prompt:
            body["prompt"] = prompt
        return await self._request("POST", "/batch/extract", json=body)

    async def get_batch_status(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch scrape's status and one page of its results."""
        return await self._request("GET", f"/batch/{job_id}", params={"page": page, "limit": limit})

    async def get_batch_extract_status(self, job_id: str, page: int = 1, limit: int = 50) -> dict:
        """Get a batch extraction's status and one page of its results."""
        return await self._request("GET", f"/batch/extract/{job_id}", params={"page": page, "limit": limit})

    async def cancel_batch(self, job_id: str) -> dict:
        """Ask a running batch scrape to stop; finished results are kept."""
        return await self._request("DELETE", f"/batch/{job_id}")

    async def cancel_batch_extract(self, job_id: str) -> dict:
        """Ask a running batch extraction to stop; finished results are kept."""
        return await self._request("DELETE", f"/batch/extract/{job_id}")

    async def create_session(self, ttl: int = 3600, cookies: dict | None = None) -> str:
        """Create a persistent session.

        @param ttl int - lifetime in seconds
        @return str - session ID
        """
        body: dict[str, Any] = {"ttl": ttl}
        if cookies:
            body["cookies"] = cookies
        return (await self._request("POST", "/session", json=body))["session_id"]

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
        client = await self._get_client()
        resp = await client.get("/health")
        if resp.status_code == 503 and resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()
        return self._check(resp)

    async def metrics(self) -> dict:
        """Get the server's metrics."""
        return await self._request("GET", "/metrics.json")

    async def map(self, url: str, **options) -> dict:
        """Discover the URLs of a site.

        @param options Any - other fields of POST /map, such as limit and search
        """
        return await self._request("POST", "/map", json={"url": url, **options})
