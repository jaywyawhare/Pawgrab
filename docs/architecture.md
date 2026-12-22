# Architecture

## Scrape Pipeline

`scrape_service.py` runs the full pipeline. Both `/scrape` and the crawl worker use it.

1. robots.txt check (1h cache, 5min on failure)
2. Per-domain rate limit
3. Fetch with curl_cffi - random Safari/Chrome/Edge TLS fingerprint
4. If challenged -> retry with different browser family
5. If JS needed (auto-detected or `wait_for_js=true`) -> Patchright with stealth
6. Readability extraction
7. Optional pre/post filters: tag exclusion, CSS scoping, word count, pruning, BM25
8. Convert to requested formats
9. Optional captures: screenshot, PDF, network, console, MHTML, media, SSL, diff

## Fetcher Escalation

```
curl_cffi (Safari TLS) -> challenge? -> different family -> still blocked? -> Patchright
```

Challenge detection covers Cloudflare, reCAPTCHA, hCaptcha, Turnstile, AWS WAF, Akamai, Imperva, DataDome, PerimeterX, Sucuri.

Patchright stealth spoofs WebGL, canvas, audio, navigator, plugins, and WebRTC. Browser pool reuses contexts.

## Error Handling

All endpoints use `PawgrabError` exceptions with machine-readable `ErrorCode` values. The exception handler in `main.py` converts these to a unified `ErrorResponse` JSON shape:

```json
{
  "success": false,
  "error": "Human-readable message",
  "code": "error_code",
  "details": null,
  "request_id": "a1b2c3d4e5f6"
}
```

Request IDs are assigned by `RequestIDMiddleware` and propagated to error responses, logs, and the `X-Request-ID` response header.

## Middleware Stack

Middleware executes from outermost to innermost on request, and innermost to outermost on response:

1. **CORS** - only when `PAWGRAB_CORS_ALLOW_ORIGINS` is set
2. **GZip** - compresses larger responses
3. **RequestIDMiddleware** - assigns the request ID, logs each request, turns unexpected errors into a `500` in the standard shape, and sets `X-Request-ID`, `X-API-Version` and `X-Response-Time`
4. **APIRateLimitMiddleware** - counts requests per client before the key is checked, so guessing keys is limited too
5. **APIKeyMiddleware** - checks `Authorization: Bearer <key>` when `PAWGRAB_API_KEY` is set
6. **BodySizeLimitMiddleware** - refuses bodies above `PAWGRAB_MAX_REQUEST_BODY_BYTES` with `413`, including chunked ones
7. **IdempotencyMiddleware** (innermost) - stores responses in Redis for 24 hours when a crawl or batch request has an `Idempotency-Key`

## Crawl

API creates a job in Redis and enqueues to ARQ. The worker:

1. Picks seed URL, initializes strategy (BFS/DFS/BestFirst)
2. Fetches page via the scrape pipeline
3. Extracts links, filters through `FilterChain` (domain, path, content type) and skips pages already seen
4. Adds new URLs to strategy queue
5. Checkpoints to Redis every 10 pages (crash recovery)
6. Publishes SSE events via Redis pub/sub
7. Fires webhook on completion

One worker runs 5 jobs at a time by default, each for at most 600 seconds.

### SSE Streaming

The SSE endpoint (`GET /crawl/{job_id}/stream`) uses Redis pub/sub with a polling loop instead of blocking `listen()`. After 15 seconds without an event it sends a heartbeat comment (`: heartbeat\n\n`), because reverse proxies close idle connections (nginx after 60s, CloudFront after 30s).

### Job Pagination

`GET /crawl/{job_id}` and `GET /batch/{job_id}` support `page` and `limit` query parameters. Responses include `total_results` (via Redis `LLEN`, O(1)) and `has_next` to indicate whether more pages are available.

## Search

The `/search` endpoint scrapes search results in parallel using `asyncio.gather` with a `Semaphore(5)` to limit concurrency.

## Agent and batch extraction

`/agent` lets a language model choose between searching, fetching a page and finishing, until it has an answer or its step or token budget is used up.

`/batch/extract` runs in the worker. For each URL it either sends the page as Markdown to the language model, or applies CSS selectors, XPath or a regular expression to the HTML.

## Firecrawl routes

`api/firecrawl_compat.py` translates `/v2` requests into the same functions the native routes use, and the results back into Firecrawl's format. Authentication, rate limits, idempotency and URL checks are shared. See [Firecrawl compatibility](firecrawl-compat.md).

## Proxy Pool

Configured via env vars or the `/proxy` API at runtime. Rotation policies: round-robin, random, least-used. Health checks run at configurable intervals. Proxies are soft-evicted after N failures with backoff cooldown. Per-proxy metrics track success rate, EMA speed, and failure counts.

## Dependencies

- **fastapi, uvicorn** - HTTP server
- **pydantic-settings** - config
- **curl_cffi** - TLS impersonation and all outgoing HTTP, including web search
- **patchright, playwright-stealth** - browser rendering
- **readability-lxml, beautifulsoup4, lxml** - parsing and content extraction
- **openai** - OpenAI-compatible language models
- **arq, redis** - job queue
- **croniter** - schedules
- **protego** - robots.txt
- **aiolimiter** - per-site rate limiting
- **typer** - CLI
- **structlog** - logging
- **pymupdf** - PDF text
- **orjson** - JSON
