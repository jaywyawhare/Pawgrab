# API Reference

All endpoints are at the API root, without a version prefix. A running server also shows this reference at `/docs`.

Set `PAWGRAB_API_KEY` to require `Authorization: Bearer <key>`. Only `/health`, `/status`, `/dashboard`, `/docs`, `/redoc` and `/openapi.json` work without the key.

The `/v2` routes imitate Firecrawl's API; see [Firecrawl compatibility](firecrawl-compat.md).

---

## Error Responses

All errors have the same JSON shape:

```json
{
  "success": false,
  "error": "Human-readable error message",
  "code": "machine_readable_code",
  "details": "Additional context (optional)",
  "request_id": "a1b2c3d4e5f6"
}
```

### Error Codes

| Code | HTTP Status | Description |
|------|-------------|-------------|
| `validation_error` | 400, 409, 413, 422 | Invalid request. `413` means the body is larger than `PAWGRAB_MAX_REQUEST_BODY_BYTES` (25 MiB) |
| `invalid_api_key` | 401 | Missing or wrong API key |
| `rate_limited` | 429 | API rate limit exceeded |
| `robots_blocked` | 403 | URL blocked by robots.txt |
| `resource_not_found` | 404 | Job or resource not found |
| `timeout` | 504 | Request timed out |
| `fetch_failed` | 502 | Failed to fetch the target URL |
| `browser_unavailable` | 503 | Browser pool not available |
| `queue_unavailable` | 503 | Redis/ARQ queue not available |
| `llm_unavailable` | 503 | No language model configured |
| `extraction_failed` | 502 | Data extraction error |
| `search_failed` | 502 | Search provider error |
| `agent_failed` | 502 | The agent could not finish |
| `session_expired` | 404 | Live session closed or expired |
| `internal_error` | 500 | Unexpected server error |

### Response Headers

Every response includes these headers:

| Header | Example | Description |
|--------|---------|-------------|
| `X-Request-ID` | `a1b2c3d4e5f6` | Unique request identifier (send your own via `X-Request-ID` header) |
| `X-API-Version` | `0.2.0` | API version |
| `X-Response-Time` | `42.3ms` | Server-side request duration |
| `X-RateLimit-Limit` | `600` | Requests allowed per minute |
| `X-RateLimit-Remaining` | `598` | Requests remaining in current window |

### Idempotency

Send an `Idempotency-Key` header (up to 255 characters) with `POST /crawl`, `/batch/scrape` or `/batch/extract` to retry safely. A repeated request gets the original response with `X-Idempotency-Replay: true`. Keys belong to one API key and last 24 hours.

- `409`: the first request with this key is still running
- `422`: the key was already used with a different body

### Rate Limiting

Rate limiting is applied per client: by API key, or by address when the key is missing or wrong. Default: 600 requests/minute, set by `PAWGRAB_API_RATE_LIMIT_RPM` and, for single keys, `PAWGRAB_API_RATE_LIMITS`. Behind a reverse proxy, also set `PAWGRAB_TRUSTED_PROXY_IPS`.

When the limit is hit, the API returns:

- HTTP `429` with `code: "rate_limited"`
- `Retry-After: 60` header
- `X-RateLimit-Remaining: 0` header

Exempt paths: `/health`, `/status`, `/metrics`, `/docs`, `/openapi.json`, `/redoc`.

---

## GET /health

```json
{
  "status": "ok",
  "version": "0.2.0",
  "checks": {
    "api": "ok",
    "redis": "ok",
    "browser_pool": "ok",
    "memory": "45.2%"
  }
}
```

Status levels:

- `ok` (200): all checks pass
- `degraded` (200): scraping works, but something is missing: the browser, or a Redis that was never configured
- `unhealthy` (503): the Redis in `PAWGRAB_REDIS_URL` cannot be reached

## GET /status

Always 200 while the API runs. Use it for container restarts.

```json
{ "status": "ok", "version": "0.2.0", "service": "pawgrab" }
```

## GET /health/capabilities

Per-capability readiness given the current configuration (distinct from `/health`, which checks infra liveness). Each capability reports `ok` (provably usable), `warn` (configured but unverifiable, or a selected backend is misconfigured), or `off` (optional and absent). Also available from the CLI: `pawgrab doctor [--json]`.

```json
{
  "status": "ok",
  "summary": { "ok": 5, "warn": 0, "off": 2 },
  "capabilities": {
    "fetch": { "status": "ok", "message": "HTTP fetch via curl_cffi TLS impersonation" },
    "browser": { "status": "ok", "message": "browser pool running" },
    "llm": { "status": "ok", "message": "openai key configured" },
    "captcha": { "status": "off", "message": "no captcha solver configured (optional)" },
    "proxies": { "status": "off", "message": "no proxies configured (optional)" },
    "search": { "status": "ok", "message": "keyless meta-search (duckduckgo)" },
    "storage": { "status": "ok", "message": "local filesystem (./pawgrab_data)" }
  }
}
```

---

## POST /scrape

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown", "text"]}'
```

**Required:** `url`.

**Options:** `formats` (default `["markdown"]` - supports `markdown`, `html`, `text`, `json`, `csv`, `xml`), `wait_for_js` (`true`/`false`/`null` for auto), `timeout` (ms, default 30000), `include_metadata` (default true), `headers`, `cookies`, `session_id` (see [Sessions](#sessions)), `cache_ttl` (seconds, `0` skips the cache), `follow_next` (join up to 20 `rel=next` pages).

**Content filtering:** `only_main_content` (default true), `llm_ready`, `excluded_tags` (e.g. `["nav", "footer"]`), `excluded_selector`, `css_selector` (scope extraction), `word_count_threshold`, `content_filter` (`"pruning"` or `"bm25"`), `content_filter_query`, `citations` (links -> footnotes), `fit_markdown_query` + `fit_markdown_top_k` (BM25 section relevance).

**Captures (requires browser):** `screenshot`, `screenshot_fullpage`, `pdf`, `capture_network`, `capture_console`, `capture_mhtml`, `capture_websocket`, `extract_media`, `capture_ssl`.

**Browser:** `browser_type` (`chromium`/`firefox`/`webkit`), `geolocation`, `text_mode` (skip images/CSS), `scroll_to_bottom`, `actions` (see below).

**Change tracking:** `monitor` + `monitor_ttl`.

**LLM enrichment (requires LLM provider, one shared LLM call):** `summary: true` adds a TL;DR to `summary`; `question` adds a grounded answer to `answer`; `highlights: true` extracts verbatim key excerpts into `highlights`.

**Selector healing:** if `css_selector` matches nothing (the site changed its markup), progressively relaxed variants of the selector are tried: pseudo-classes stripped first, then the individual class/id tokens, then the bare tag. A warning in the response says when this happened, or when nothing matched and the main content was returned instead.

### Page Actions

Array of sequential browser actions before extraction. Each has a `type`:

| Type | Fields |
|---|---|
| `click`, `wait_for`, `check`, `uncheck`, `focus`, `hover`, `submit_form` | `selector` |
| `type` | `selector`, `text` |
| `select` | `selector`, `text` (option value) |
| `fill_form` | `form_data`: selector to value |
| `press_key` | `text` (key name such as `Enter`) |
| `scroll` | `direction` (`up`/`down`), `amount` (pixels, default 500) |
| `wait` | `amount` (milliseconds) |
| `execute_js` | `text` (JavaScript) |
| `screenshot` | none |

### Response

```json
{
  "success": true,
  "url": "https://example.com",
  "warnings": [],
  "metadata": { "title": "...", "description": "...", "language": "en", "url": "...", "status_code": 200, "word_count": 450 },
  "markdown": "...",
  "html": null,
  "text": null
}
```

Only requested formats/captures are populated. Also includes `json_data`, `csv_data`, `xml_data`, `screenshot_base64`, `pdf_base64`, `diff`, `network_requests`, `console_logs`, `websocket_messages`, `mhtml_base64`, `media`, `ssl_certificate`, `screenshot_diff`, `summary`, `answer`, `highlights` - all null unless requested. `cache_hit` tells whether the result came from the cache.

**Errors:** 400 `validation_error` (private address), 403 `robots_blocked`, 502 `fetch_failed`, 503 `browser_unavailable`, 504 `timeout`.

---

## POST /agent

Multi-step extraction from a plain-language goal. See [Agent](agent.md).

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Extract the pricing tiers", "urls": ["https://example.com/pricing"]}'
```

**Required:** `prompt`.

**Options:** `urls`, `schema`, `effort` (`low`/`medium`/`high`), `max_steps`, `allowed_domains`, `timeout`.

Returns `data`, `sources`, `steps` and `total_tokens`.

**Errors:** 502 `agent_failed`, 503 `llm_unavailable`.

---

## Live sessions

Keep a page open and control it. See [Live interact](interact.md).

- **POST /scrape/live** - Open a page. Returns a `scrape_id`.
- **POST /scrape/{scrape_id}/interact** - Run `actions`, or a `prompt` with `mode: "ai"`.
- **GET /scrape/{scrape_id}/live.png** - Current screenshot.
- **DELETE /scrape/{scrape_id}** - Close the page.

---

## POST /crawl

Async - returns 202 with a job ID.

```bash
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-unique-key' \
  -d '{"url": "https://example.com", "max_pages": 20}'
```

**Required:** `url`.

**Options:** `max_pages` (default 10, max 500), `max_depth` (default 3, max 10), `formats`, `include_metadata`, `webhook_url`, `resume_job_id`, `strategy` (`"bfs"`, `"dfs"`, `"best_first"`), `allowed_domains`, `blocked_domains`, `include_path_patterns`, `exclude_path_patterns`, `keywords` (for best_first scoring). Path patterns are regular expressions such as `^/docs/`.

**Errors:** 404 `resource_not_found` (resume job), 409 `validation_error` (the job to resume is queued or still running), 503 `queue_unavailable`.

### GET /crawl

List crawl jobs, newest first. Query params: `page`, `limit`.

### DELETE /crawl/{job_id}

Cancel a crawl. The worker stops before the next page.

### GET /crawl/{job_id}

Poll status. Query params: `page` (default 1), `limit` (default 50, max 200).

```json
{
  "job_id": "a1b2c3d4e5f6",
  "status": "completed",
  "pages_scraped": 5,
  "total_pages": 5,
  "results": [ ... ],
  "error": null,
  "page": 1,
  "limit": 50,
  "total_results": 5,
  "has_next": false
}
```

Status: `queued` -> `in_progress` -> `completed` | `failed` | `cancelled`.

**Pagination:** `page` and `limit` control which slice of results is returned. `total_results` gives the total count (O(1) via Redis LLEN). `has_next` indicates whether more pages are available.

**Errors:** 400 `validation_error` (invalid job ID), 404 `resource_not_found`.

### GET /crawl/{job_id}/stream

SSE stream. Events: `page_scraped` and `error` for each page, then one of `completed`, `failed` or `cancelled`.

After about 15 seconds without an event it sends a heartbeat comment (`: heartbeat`), so that reverse proxies do not close the connection.

**Errors:** 400 `validation_error`, 404 `resource_not_found`.

---

## POST /batch/scrape

Async - returns 202 with a job ID.

```bash
curl -X POST http://localhost:8000/batch/scrape \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-batch-key' \
  -d '{"urls": ["https://a.com", "https://b.com"]}'
```

**Required:** `urls` (1-100).

**Options:** `formats`, `include_metadata`, `wait_for_js`, `webhook_url`.

**Errors:** 503 `queue_unavailable`.

### GET /batch/{job_id}

Same pagination as crawl (`page`, `limit`, `total_results`, `has_next`). Returns `urls_scraped`, `total_urls`, `results`.

**Errors:** 400 `validation_error`, 404 `resource_not_found`.

### DELETE /batch/{job_id}

Cancel a batch. Pages in progress are dropped, finished results are kept, and the status becomes `cancelled`.

**Errors:** 400 `validation_error`, 404 `resource_not_found` (also when the batch has already ended).

---

## POST /batch/extract

Structured extraction from up to 100 URLs. Returns 202 with a job ID.

```bash
curl -X POST http://localhost:8000/batch/extract \
  -H 'Content-Type: application/json' \
  -d '{"urls": ["https://example.com/a"], "strategy": "css", "selectors": {"title": "h1"}}'
```

**Required:** `urls`, and the field the strategy needs: `prompt` (`llm`, the default), `selectors` (`css`), `xpath_queries` (`xpath`) or `patterns` (`regex`). See [Extraction](extraction.md).

**Options:** `json_schema`, `schema_hint`, `webhook_url`.

### GET /batch/extract/{job_id}

Same pagination as crawl. Returns `urls_extracted`, `total_urls`, `results`.

### DELETE /batch/extract/{job_id}

Cancel an extraction, with the same rules as a batch scrape.

---

## Webhooks

`webhook_url` on a crawl, batch or schedule gets one POST when the job ends:

```json
{ "job_id": "a1b2c3d4e5f6", "job_type": "crawl", "status": "completed", "pages_scraped": 5, "total_pages": 5, "error": null }
```

The URL must be public, and redirects are not followed. A delivery that fails is tried again, so the same job can arrive twice.

With `PAWGRAB_WEBHOOK_SECRET` set, every delivery is signed:

| Header | Value |
|---|---|
| `X-Pawgrab-Timestamp` | Unix time of this delivery attempt |
| `X-Pawgrab-Signature-V2` | `sha256=` and the HMAC-SHA256 of the timestamp, a dot and the raw body |
| `X-Pawgrab-Signature` | `sha256=` and the HMAC-SHA256 of the body alone. Kept for older receivers; it does not stop someone from sending a captured delivery again |

Check the signature on the raw body and refuse old timestamps:

```python
import hashlib, hmac, time


def is_genuine(headers, body: bytes, secret: str) -> bool:
    timestamp = headers.get("X-Pawgrab-Timestamp", "")
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > 300:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers.get("X-Pawgrab-Signature-V2", ""))
```

---

## POST /search

Search the web and scrape the results in parallel.

```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "python web scraping", "num_results": 5}'
```

**Required:** `query` (1-500 chars).

**Options:** `num_results` (default 5, max 10), `formats`, `include_metadata`, `include_domains` / `exclude_domains` (domain scoping, subdomains included, e.g. `exclude_domains: ["pinterest.com"]`), `scrape` (false = search results only), `prefer_index` (use the content index for markdown), plus search controls: `page`, `time_range`, `safesearch`, `region`, `category`.

Returns `results` (scraped pages), `total`, `failed_urls`, `search_results` (titles, links and snippets), `answers`, `infoboxes` and `suggestions`.

**Errors:** 502 `search_failed`.

---

## POST /parse

Run raw HTML through the extraction pipeline without fetching. Cleaning, selectors and formats work as in `/scrape`.

```bash
curl -X POST http://localhost:8000/parse \
  -H 'Content-Type: application/json' \
  -d '{"html": "<html><body><article><h1>Title</h1></article></body></html>", "formats": ["markdown"]}'
```

**Required:** `html` (up to 5 MB).

**Options:** `url` (source URL for metadata), `formats`, `css_selector`, `excluded_tags`, `excluded_selector`, `word_count_threshold`, `content_filter`, `content_filter_query`.

Returns `success`, `markdown`/`html`/`text`/`json_data`/`csv_data`/`xml_data` (per requested format), `title`.

---

## POST /transcript

Extract a YouTube video's caption track as structured, timestamped segments. It reads the published captions, without audio download or speech-to-text.

```bash
curl -X POST http://localhost:8000/transcript \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://youtu.be/dQw4w9WgXcQ", "languages": ["en"]}'
```

**Required:** `url` (watch, shorts, embed, or youtu.be).

**Options:** `languages` (preferred caption language codes in priority order).

Returns `success`, `video_id`, `title`, `language`, `auto_generated`, `segments` (`[{start, duration, text}]`), `text` (joined). When the video has no captions, returns `success: false` with `error`.

---

## POST /feed

Parse an RSS 2.0 or Atom feed into structured items.

```bash
curl -X POST http://localhost:8000/feed \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/feed.xml", "limit": 50}'
```

**Required:** `url`.

**Options:** `limit` (default 50, max 500).

Returns `success`, `type` (`rss`/`atom`), `title`, `link`, `description`, `items` (`[{title, link, published, summary, id, author}]`), `count`.

---

## POST /reddit

Read a Reddit post (with a bounded comment tree) or a subreddit/listing's posts via the public `.json` endpoint, without a login or API key.

```bash
curl -X POST http://localhost:8000/reddit \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.reddit.com/r/python/comments/abc/some_title/"}'
```

**Required:** `url` (post, subreddit, or listing).

**Options:** `limit` (posts for a listing URL, default 50, max 100).

Returns `success`, `kind` (`post`/`listing`), and either `post` + `comments` (nested `[{author, body, score, created_utc, replies}]`) or `posts`.

---

## POST /github

Read GitHub repository metadata via the public REST API, without a token (the unauthenticated rate limit applies).

```bash
curl -X POST http://localhost:8000/github \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://github.com/psf/requests"}'
```

**Required:** `url` (`github.com/owner/repo`).

Returns `success`, `full_name`, `description`, `owner`, `stars`, `forks`, `watchers`, `open_issues`, `language`, `topics`, `license`, `default_branch`, `homepage`, `archived`, and `created_at`/`updated_at`/`pushed_at`.

---

## POST /read

Auto-detect the URL's platform and route to the best reader: YouTube videos → transcript, Reddit → post/listing, GitHub repos → metadata, RSS/Atom feeds → feed items, everything else → a web scrape.

```bash
curl -X POST http://localhost:8000/read \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://youtu.be/dQw4w9WgXcQ"}'
```

**Required:** `url`.

**Options:** `languages` (used when the URL is a video), `limit` (feed items), `formats` (used on the web-scrape fallback).

Returns `success`, `kind` (`youtube`/`reddit`/`github`/`feed`/`web`), `url`, and whichever of `transcript`/`reddit`/`github`/`feed`/`scrape` applies.

---

## POST /map

Discover URLs from sitemap, falls back to homepage links.

**Required:** `url`.

**Options:** `include_subdomains` (default false), `limit` (default 5000, max 10000), `search` (sort URLs by relevance to this text).

Returns `urls`, `total`, `source` (`"sitemap"` when one was found, otherwise links from the page) and, with `search`, `scores`.

**Errors:** 400 `validation_error` (private address), 502 `fetch_failed`.

---

## Content index

Search pages that were already scraped. See [Content index](index-search.md).

- **POST /index/search** - Body: `query`, `k` (default 10, max 100), `include_content`.
- **GET /index/stats** - Number of entries.
- **DELETE /index/{domain}** - Remove a domain.

---

## Sessions

Keep cookies and headers between scrapes. Pass the ID as `session_id` to `/scrape`.

- **POST /session** - Body: `ttl` (60 to 86400 seconds, default 3600), `cookies`, `headers`. Returns `session_id`.
- **GET /session/{session_id}** - Show it.
- **PUT /session/{session_id}** - Merge `cookies`, `local_storage` and `headers`.
- **DELETE /session/{session_id}** - Delete it.

---

## Schedules

Run a crawl on a cron schedule. A worker must be running.

- **POST /schedule** - Body: `url` and `cron` (for example `*/30 * * * *`), plus `max_pages`, `max_depth`, `formats`, `strategy`, `webhook_url`.
- **GET /schedules** - List all.
- **GET /schedule/{schedule_id}** - Show one.
- **DELETE /schedule/{schedule_id}** - Delete one.

---

## Proxy Pool

A proxy resolves names and connects on its own, so Pawgrab cannot fully block private addresses in browser traffic sent through one. Use proxies that cannot reach your internal network.

- **POST /proxy/pool** - Add proxy. Body: `{"url": "http://user:pass@host:port"}`.
- **DELETE /proxy/pool/{proxy_url}** - Remove (URL-encode the path). Errors: 404 `resource_not_found`.
- **GET /proxy/pool** - List all.
- **GET /proxy/pool/stats** - Pool stats.

---

## Monitoring

- **GET /metrics** - Prometheus text.
- **GET /metrics.json** - The same numbers as JSON. Both cover all API and worker processes that share the Redis database, are at most a few seconds behind, and keep counting across restarts. Without Redis they cover only the process that answers.
- **GET /metrics/browser-pool** - Browser pool state.
- **GET /dead-letters** - Jobs that failed for good. Query param: `limit` (default 100, max 1000).
- **GET /usage** - Requests by endpoint since the process started.
- **GET /usage/{client_key}** - The caller's own usage.
- **GET /dashboard** - Dashboard page. Public and without data; it asks for the API key.
