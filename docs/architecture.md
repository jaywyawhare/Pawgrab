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
   A URL that returns a file skips steps 5 to 7: `engine/documents/` turns it into HTML first
9. Optional captures: screenshot, PDF, network, console, MHTML, media, SSL, diff

## Fetcher Escalation

```
curl_cffi (Safari TLS) -> challenge? -> different family -> still blocked? -> Patchright
```

[Anti-bot evasion](anti-bot.md) lists the challenges it detects.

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
3. **RequestIDMiddleware** - assigns the request ID, logs each request and adds it to the activity log, turns unexpected errors into a `500` in the standard shape, and sets `X-Request-ID`, `X-API-Version` and `X-Response-Time`
4. **KeyAccessMiddleware** - looks up a managed key, runs the request under its domain limits and enforces its `max_concurrency`. Only when `PAWGRAB_API_KEY` is set
5. **APIRateLimitMiddleware** - counts requests per client before the key is checked, so guessing keys is limited too
6. **APIKeyMiddleware** - refuses requests without a valid key when `PAWGRAB_API_KEY` is set
7. **BodySizeLimitMiddleware** - refuses bodies above `PAWGRAB_MAX_REQUEST_BODY_BYTES` with `413`, including chunked ones
8. **IdempotencyMiddleware** (innermost) - stores responses in Redis for 24 hours when a crawl, batch, agent job or monitor request has an `Idempotency-Key`

## Crawl

API creates a job in Redis and enqueues to ARQ. The worker:

1. Picks seed URL, initializes strategy (BFS/DFS/BestFirst)
2. Fetches page via the scrape pipeline
3. Extracts links, filters through `FilterChain` (domain, path, content type) and skips pages already seen
4. Adds new URLs to strategy queue
5. Checkpoints to Redis every 10 pages or 2 percent of the pages done, whichever is more (crash recovery)
6. Publishes SSE events via Redis pub/sub
7. Sends webhooks: the final one, and progress events if asked for

One worker runs 5 jobs at a time by default. A run ends after at most 600 seconds; a crawl or batch that made progress is queued again and continues, up to `PAWGRAB_MAX_JOB_DURATION`.

The options of a job, `scrape_options` included, are stored in its Redis hash and not in the queue entry, so cookies and headers do not reach the queue log.

### SSE Streaming

The SSE endpoint (`GET /crawl/{job_id}/stream`) uses Redis pub/sub with a polling loop instead of blocking `listen()`. After 15 seconds without an event it sends a heartbeat comment (`: heartbeat\n\n`), because reverse proxies close idle connections (nginx after 60s, CloudFront after 30s).

### Job Pagination

`GET /crawl/{job_id}` and `GET /batch/{job_id}` support `page` and `limit` query parameters. Responses include `total_results` (via Redis `LLEN`, O(1)) and `has_next`.

## Search

The `/search` endpoint scrapes search results in parallel using `asyncio.gather` with a `Semaphore(5)` to limit concurrency.

Verticals other than `web` ask several public APIs at once (`engine/verticals.py`, `engine/papers.py`). Their lists and a BM25 text match are merged by reciprocal rank fusion, which also joins duplicates.

`/answer` (`ai/answer.py`) searches, reads the best pages and has the language model reply with statements and quotes. Each quote is matched against the page text before it becomes a citation. The model never chooses a URL to fetch.

## Product, site and brand data

- `/product` (`engine/product.py`) merges the data a shop page publishes: Shopify JSON, JSON-LD, microdata, embedded page state and OpenGraph, trusted in that order.
- `/extract/site` (`engine/sites/`) picks a parser from a registry by URL. Most call the site's public API.
- `/brand`, `/styleguide` and `/logo` (`engine/brand.py`, `styleguide.py`, `logos.py`) measure computed styles in the browser, or read the stylesheets without one.

## Monitors

The worker looks for due monitors every minute and claims each time slot in one Redis transaction, so it runs once even with several workers. The first run stores a snapshot. Later runs compare with it, and a difference is read a second time before it is recorded. Webhook events are stored in Redis until the receiver accepts them or the retries run out.

## Agent and batch extraction

`/agent` lets a language model choose between searching, fetching a page and finishing, until it has an answer or its step, token or time budget is used up. `/agent/jobs` runs the same loop in the worker and stores each step for the trace and the event stream.

`/batch/extract` runs in the worker. For each URL it either sends the page as Markdown to the language model, or applies CSS selectors, XPath or a regular expression to the HTML.

## API keys

A managed key is stored as a SHA-256 digest with its scopes and limits (`engine/api_keys.py`). While a request or job runs, its key is held in a context variable (`engine/access.py`). Every URL check asks it whether the domain is allowed, and stores write its ID on what they create, so that other keys cannot see it. The scope of an endpoint is the first tag of its route.

## Browser sessions and profiles

`engine/live_session.py` keeps the pages of `/scrape/live` and `/browser/sessions` in the memory of the API process and closes them after their idle or total time. `engine/profiles.py` stores cookies and local storage in Redis, encrypted when a key is set. A session that saves its profile holds a lock, renewed while it is open, which lapses within 5 minutes of a crash.

## Documents

`engine/documents/` finds the type of a file from its content. Plain text formats are converted in the server; all others in a child process with limits on memory, CPU time and duration, and without API keys in its environment.

## Proxy Pool

Configured by environment variables or the `/proxy/pool` API at runtime. Rotation policies: round-robin, random, least-used. Health checks run at configurable intervals. Proxies are soft-evicted after N failures with backoff cooldown. Per-proxy metrics track success rate, EMA speed, and failure counts.

## Dependencies

- **fastapi, uvicorn** - HTTP server
- **pydantic-settings** - config
- **curl_cffi** - TLS impersonation and all outgoing HTTP, including web search
- **patchright, playwright-stealth** - browser rendering
- **readability-lxml, beautifulsoup4, lxml** - parsing and content extraction
- **openai** - OpenAI-compatible language models
- **arq, redis** - job queue
- **croniter** - schedules and monitors
- **protego** - robots.txt
- **aiolimiter** - per-site rate limiting
- **typer** - CLI
- **structlog** - logging
- **pymupdf** - PDF text and local OCR
- **python-docx, openpyxl, python-pptx, xlrd, pillow** - Office files and WebP and AVIF images, with the `documents` extra
- **cryptography** - encryption of browser profiles
- **regex** - path patterns with a time limit
- **orjson** - JSON
