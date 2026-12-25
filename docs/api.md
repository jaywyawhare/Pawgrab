# API Reference

All endpoints are at the API root, without a version prefix. A running server also shows this reference at `/docs`.

Set `PAWGRAB_API_KEY` to require `Authorization: Bearer <key>`. That key is the admin key, and it can [create more keys](#api-keys) with their own limits. Only `/health`, `/status`, `/dashboard`, `/docs`, `/redoc` and `/openapi.json` work without the key.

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
| `invalid_api_key` | 401 | Missing, wrong, revoked or expired API key |
| `insufficient_scope` | 403 | The API key may not use this endpoint |
| `domain_not_allowed` | 403 | The API key may not read this domain |
| `rate_limited` | 429 | API rate limit or the key's `max_concurrency` exceeded, or a site read by `/extract/site` is limiting this server |
| `robots_blocked` | 403 | URL blocked by robots.txt |
| `resource_not_found` | 404 | Job, resource or page not found |
| `timeout` | 504 | Request timed out |
| `fetch_failed` | 502 | Failed to fetch the target URL |
| `browser_unavailable` | 503 | Browser pool not available |
| `queue_unavailable` | 503 | Redis/ARQ queue not available |
| `llm_unavailable` | 503 | No language model configured |
| `extraction_failed` | 403, 502 | Data extraction error. `403` means an account that is only visible when signed in |
| `search_failed` | 502 | Search provider or paper index error |
| `agent_failed` | 502 | The agent or the answer could not finish |
| `session_expired` | 404 | Live page or browser session closed or expired |
| `unsupported_document` | 415, 501 | File type not supported, or not without another package |
| `document_unreadable` | 422 | File damaged or password protected |
| `profile_busy` | 409 | Browser profile is being written by something else |
| `profile_unreadable` | 409 | Browser profile was encrypted with another key |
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

Browser code on another origin that `PAWGRAB_CORS_ALLOW_ORIGINS` allows can read `Retry-After`, `X-Idempotency-Replay`, `X-Job-Status`, `X-Total-Results`, `X-Request-ID`, the `X-RateLimit-*` and the `X-Logo-*` headers.

### Idempotency

Send an `Idempotency-Key` header (up to 255 characters) with `POST /crawl`, `/batch/scrape`, `/batch/extract`, `/agent/jobs` or `/monitors` to retry safely. A repeated request gets the original response with `X-Idempotency-Replay: true`. Keys belong to one API key and last 24 hours.

- `409`: the first request with this key is still running
- `422`: the key was already used with a different body
- `400`: the key is longer than 255 characters

### Rate Limiting

Rate limiting is applied per client: by API key, or by address when the key is missing or wrong. Default: 600 requests/minute, set by `PAWGRAB_API_RATE_LIMIT_RPM` and, for a single [API key](#api-keys), by its `rate_limit_rpm`. Behind a reverse proxy, also set `PAWGRAB_TRUSTED_PROXY_IPS`.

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

**Page outputs:** `links`, `images`, `image_dimensions`, `emails`, `phone_numbers`, `page_metadata`, `raw_html`, `raw_base64` (all default false) and `parse_rules` (your own fields by CSS selector). `include_links` and `include_images` (default true) shape the markdown only. See [Page outputs](scraping.md#page-outputs) for the fields and limits.

**Captures (requires browser):** `screenshot`, `screenshot_fullpage`, `screenshot_options`, `pdf`, `pdf_options`, `network_urls`, `capture_network`, `capture_console`, `capture_mhtml`, `capture_websocket`, `extract_media`, `capture_ssl`.

**Browser:** `browser_type` (`chromium`/`firefox`/`webkit`), `geolocation`, `text_mode` (skip images/CSS), `scroll_to_bottom`, `actions` (see below), `viewport`, `mobile`, `color_scheme` (`light`/`dark`), `wait_until` (`domcontentloaded`/`load`/`networkidle`), `wait_for_selector`, `block_popups`, `block_ads`, `profile` (a saved [browser profile](#browser-profiles)). See [Browser options](scraping.md#browser-options) for the fields and conflicts.

**Files:** `document` with `pages`, `ocr` (`off`, `local`, `auto`, `force`; default `local`) and `include_pages`, for URLs that return a PDF, Office file, image or other [document](documents.md).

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

Only requested formats/captures are populated. Also includes `json_data`, `csv_data`, `xml_data`, `screenshot_base64`, `pdf_base64`, `diff`, `network_requests`, `network_responses`, `console_logs`, `websocket_messages`, `mhtml_base64`, `media`, `ssl_certificate`, `screenshot_diff`, `summary`, `answer`, `highlights`, `document` (details of a file), and the page outputs `links`, `images`, `emails`, `phone_numbers`, `page_metadata`, `parsed`, `raw_html`, `raw_base64` - all null unless requested. `cache_hit` tells whether the result came from the cache.

**Errors:** 400 `validation_error` (private address), 403 `robots_blocked`, 422 `validation_error` (options that contradict each other), 502 `fetch_failed`, 503 `browser_unavailable`, 504 `timeout`. With `profile` also 404 `resource_not_found`, 409 `profile_unreadable` and 503 `queue_unavailable`.

## GET /r/{url}

Read a page as Markdown text. See [Read a page with GET](scraping.md#read-a-page-with-get).

```bash
curl "http://localhost:8000/r/example.com?_format=text"
```

**Options:** `_format` (`markdown`, `html`, `text`), `_selector`, `_exclude`, `_main`, `_js`, `_timeout`, `_cache_ttl`, `_session`. Every other query parameter goes to the page.

Returns text, or the JSON of `POST /scrape` with `Accept: application/json`. The errors are those of `/scrape`.

---

## POST /agent

Multi-step extraction from a plain-language goal. See [Agent](agent.md).

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Extract the pricing tiers", "urls": ["https://example.com/pricing"]}'
```

**Required:** `prompt`.

**Options:** `urls`, `schema`, `effort` (`low`/`medium`/`high`), `max_steps`, `allowed_domains`, `timeout`, `only_urls`, `max_tokens` (2000 to 5000000), `max_seconds` (5 to 7200).

Returns `success`, `data`, `sources`, `field_sources`, `steps`, `stop_reason`, `partial`, `total_tokens`, `llm_tokens` and `error`.

**Errors:** 422 `validation_error` (also for an invalid `schema`), 502 `agent_failed`, 503 `llm_unavailable`.

### POST /agent/jobs

The same run in the background. Takes the body of `/agent` plus `webhook_url`, and returns 202 with a `job_id`. See [Jobs](agent.md#jobs).

- **GET /agent/jobs** - List, newest first. Query params: `page`, `limit` (default 50, max 200).
- **GET /agent/jobs/{job_id}** - `status`, `steps_taken` and, once it has ended, `result`.
- **GET /agent/jobs/{job_id}/trace** - The steps so far. Query params: `page`, `limit`.
- **GET /agent/jobs/{job_id}/events** - SSE stream of `step` events, then `completed`, `failed` or `cancelled`. Send `Last-Event-ID` to continue.
- **DELETE /agent/jobs/{job_id}** - Cancel.

**Errors:** 400 `validation_error` (invalid job ID), 404 `resource_not_found`, 422 `validation_error`, 503 `queue_unavailable`. A job without a language model is accepted and then fails.

---

## Live sessions

Keep a page open and control it. See [Live interact](interact.md).

- **POST /scrape/live** - Open a page. Returns a `scrape_id`.
- **POST /scrape/{scrape_id}/interact** - Run `actions`, or a `prompt` with `mode: "ai"`.
- **GET /scrape/{scrape_id}/live.png** - Current screenshot.
- **DELETE /scrape/{scrape_id}** - Close the page.

---

## Browser sessions

An open page that can start blank or from a saved profile. See [Browser sessions and profiles](browser-sessions.md).

- **POST /browser/sessions** - Open one. Body, all optional: `url`, `formats`, `timeout`, `ttl` (30 to 86400), `idle_ttl` (10 to 3600), `profile`, `save_profile`. Returns `id`, the page and `expires_at`.
- **GET /browser/sessions** - Open sessions of this server process.
- **GET /browser/sessions/{session_id}** - Current URL and expiry.
- **POST /browser/sessions/{session_id}/interact** - Body: `url`, `actions`, or `prompt` with `mode: "ai"`, plus `formats` and `timeout`.
- **GET /browser/sessions/{session_id}/screenshot** - PNG of the page.
- **DELETE /browser/sessions/{session_id}** - End it. Returns `profile_saved`.

```bash
curl -X POST http://localhost:8000/browser/sessions \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "idle_ttl": 120}'
```

**Errors:** 400 `validation_error` (private address), 403 `robots_blocked`, 404 `session_expired` or `resource_not_found` (profile), 409 `profile_busy` or `profile_unreadable`, 502 `fetch_failed`, 503 `browser_unavailable` (no browser or too many sessions) or `llm_unavailable`.

## Browser profiles

Cookies and local storage saved under a name, for `profile` in `/scrape`, `/crawl` and `/browser/sessions`.

- **GET /browser/profiles** - List. Query params: `page`, `limit` (default 50, max 200).
- **PUT /browser/profiles/{name}** - Create or replace. Body: `cookies`, `local_storage`, `description`.
- **GET /browser/profiles/{name}** - Its sites, counts and save times, never the values.
- **DELETE /browser/profiles/{name}** - Delete it.

**Errors:** 404 `resource_not_found`, 409 `profile_busy` or `validation_error` (500 profiles exist), 413 `validation_error` (more than 2 MB), 422 `validation_error`, 503 `queue_unavailable`.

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

**Options:** `max_pages` (default 10, max `PAWGRAB_CRAWL_MAX_PAGES`, 10000), `max_depth` (default 3, max 10), `formats`, `include_metadata`, `webhook_url`, `resume_job_id`, `strategy` (`"bfs"`, `"dfs"`, `"best_first"`), `allowed_domains`, `blocked_domains`, `include_path_patterns`, `exclude_path_patterns`, `keywords` (for best_first scoring). Path patterns are regular expressions such as `^/docs/`.

**Scope:** `scrape_options` (any `/scrape` option for every page), `profile`, `sitemap` (`include`, `skip`, `only`), `ignore_query_parameters`, `dedupe_similar_urls`, `prompt` (settings from plain language; needs a language model).

**Speed and limits:** `delay` (0 to 60 seconds), `max_concurrency` (1 to 100), `max_duration` (seconds, at least 10).

**Events:** `webhook_events` (`started`, `page`, `completed`, `failed`, `cancelled`; default: the final one only).

See the [Crawling guide](crawling.md) for each. Returns `job_id`, `status`, `url` and, with `prompt`, the generated `settings`.

**Errors:** 404 `resource_not_found` (resume job or profile), 409 `validation_error` (the job to resume is queued or still running), 502 `extraction_failed` (the model could not turn `prompt` into settings), 503 `queue_unavailable` or `llm_unavailable`.

### POST /crawl/preview

Show the `settings` that a prompt would produce, without crawling. **Required:** `url`, `prompt` (up to 2000 characters).

```bash
curl -X POST http://localhost:8000/crawl/preview \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "prompt": "the docs only"}'
```

**Errors:** 400 `validation_error` (private address), 502 `extraction_failed`, 503 `llm_unavailable`.

### GET /crawl

List crawl jobs, newest first. Query params: `page`, `limit`.

### GET /crawl/active

List the crawls that are queued or running, newest first. Query param: `limit` (default 50, max 200). Returns `crawls` (`[{job_id, url, status, pages_scraped, max_pages, max_depth, created_at}]`) and `total`.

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
  "has_next": false,
  "error_count": 0,
  "stop_reason": null
}
```

Status: `queued` -> `in_progress` -> `completed` | `failed` | `cancelled`.

**Pagination:** `total_results` is the total count, and `has_next` tells whether there are more pages.

`error_count` counts the entries of the error list. `stop_reason` names the limit that ended a crawl early: `max_pages`, `max_duration` or `result_size`.

**Errors:** 400 `validation_error` (invalid job ID), 404 `resource_not_found`.

### GET /crawl/{job_id}/errors

Pages that failed or were refused, `robots.txt` blocks included. Query params: `page`, `limit` (default 100, max 500). Returns `errors` (`[{url, error, code, status_code, at}]`), `total` and `has_next`.

### GET /crawl/{job_id}/download

Every result so far as NDJSON (`application/x-ndjson`), one page per line. The headers `X-Total-Results` and `X-Job-Status` tell the count and the state of the job.

**Errors of both:** 400 `validation_error`, 404 `resource_not_found`.

### GET /crawl/{job_id}/stream

SSE stream. Events: `page_scraped` and `error` for each page, then one of `completed`, `failed` or `cancelled`.

After about 15 seconds without an event it sends a heartbeat comment (`: heartbeat`), so that reverse proxies keep the connection open.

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

**Required:** `urls` (1 to `PAWGRAB_BATCH_MAX_URLS`, 10000).

**Options:** `formats`, `include_metadata`, `wait_for_js`, `scrape_options` (any `/scrape` option for every page), `max_concurrency` (1 to 100), `ignore_invalid_urls` (skip malformed URLs and return them in `invalid_urls`), `webhook_url`, `webhook_events`.

Returns `job_id`, `status`, `total_urls` and `invalid_urls`.

**Errors:** 404 `resource_not_found` (profile), 422 `validation_error`, 503 `queue_unavailable`.

### GET /batch/{job_id}

Same pagination as crawl (`page`, `limit`, `total_results`, `has_next`). Returns `urls_scraped`, `total_urls`, `results`, `error_count`.

**GET /batch/{job_id}/errors** and **GET /batch/{job_id}/download** work as for crawls. The errors include the URLs that `ignore_invalid_urls` skipped.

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

Same pagination as crawl. Returns `urls_extracted`, `total_urls`, `results`, `error_count`.

**GET /batch/extract/{job_id}/errors** and **GET /batch/extract/{job_id}/download** work as for crawls.

### DELETE /batch/extract/{job_id}

Cancel an extraction, with the same rules as a batch scrape.

---

## Webhooks

`webhook_url` on a crawl, batch, agent job or schedule gets a POST when the job ends. See [Webhooks](webhooks.md) for payloads, progress events, retries and signatures.

- **GET /webhooks/deliveries** - Deliveries of the last 7 days, newest first. Query params: `job_id`, `status` (`pending`, `delivered`, `retrying`, `failed`), `page`, `limit` (default 50, max 200).
- **GET /webhooks/deliveries/{delivery_id}** - One delivery with its `payload` and `attempts`.
- **POST /webhooks/deliveries/{delivery_id}/redeliver** - Send it again now.
- **POST /webhooks/test** - Body: `url`. Sends a sample payload once and returns `delivered`, `status_code`, `error`, `duration_ms`, `at` and `signed`.

**Errors:** 400 `validation_error` (the test URL is a private address), 404 `resource_not_found`, 409 `validation_error` (the delivery is being sent right now).

---

## POST /search

Search the web, news, papers, developer sources or government sites, and scrape the results in parallel. See [Search and answers](search.md).

```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "python web scraping", "num_results": 5}'
```

**Required:** `query` (1-500 chars).

**Results:** `num_results` (default 5, max 10), `page` (max 20), `queries` (up to 4 more queries, merged without duplicates), `scrape` (default true; false returns search results only), `formats`, `include_metadata`, `prefer_index` (use the content index for markdown).

**What to search:** `vertical` (`web`, `news`, `papers`, `developer`, `government`), `developer_types` (`repos`, `issues`, `questions`, `packages`, `docs`), `include_domains` / `exclude_domains` (up to 50 each, subdomains included, e.g. `exclude_domains: ["pinterest.com"]`), `region` (default `us-en`), `safesearch` (0 to 2), `category` (`general`, `news`, `images`, `videos`; only `web`).

**Dates and order:** `time_range` (`day`, `week`, `month`, `year`), `from_date` / `to_date` (`YYYY-MM-DD`; `news`, `papers` and `government` only), `sort` (`relevance` or `date`; `date` not for `web`).

**Passages:** `highlights` adds the best matching passages of each page, without a language model, and `highlight_chars` sets their combined length (default 1000, 100 to 5000).

Returns `results` (scraped pages), `total`, `failed_urls`, `search_results`, `answers`, `infoboxes`, `suggestions`, `corrections`, `unresponsive_engines`, `served_by`, `timings` and `page`. Each search result has `position`, `title`, `link`, `snippet`, `type`, `engines` and `score`, plus the fields of its vertical, `queries` when several were sent, and `highlights` when asked for.

**Errors:** 422 `validation_error` (options that do not fit the vertical), 502 `search_failed`.

## GET /s/{query}

Search results as a Markdown list. See [Search with GET](search.md#search-with-get).

```bash
curl "http://localhost:8000/s/fastapi+tutorial?num=3&site=github.com"
```

**Options:** `num` (1 to 10, default 5), `page`, `site` (repeatable), `time_range`, `region`, `read` (also read each page). Returns the JSON of `POST /search` with `Accept: application/json`.

---

## POST /answer

Answer a question from the web with numbered, checked citations. Needs a language model. See [Answers](search.md#answers).

```bash
curl -X POST http://localhost:8000/answer \
  -H 'Content-Type: application/json' \
  -d '{"question": "How long is a US drone registration valid?", "depth": "fast"}'
```

**Required:** `question` (1-2000 chars).

**Options:** `schema`, `urls` (max 10), `include_domains`, `exclude_domains` (max 50 each), `time_range`, `region`, `depth` (`fast`, `standard`, `deep`; default `standard`), `timeout` (ms, 5000 to 300000; default 30000, 60000 or 150000 by depth).

Returns `success`, `question`, `answer`, `citations` (`[{number, url, title, published_at, passage}]`), `data`, `field_sources`, `unsupported`, `dropped_citations`, `sources` (`[{url, title, published_at, cited, highlights}]`), `queries`, `partial`, `warnings` and `error`.

**Errors:** 422 `validation_error`, 502 `search_failed` or `agent_failed`, 503 `llm_unavailable`.

---

## GET /papers

Look up a research paper, or search inside it. See [Papers](search.md#papers).

```bash
curl "http://localhost:8000/papers?id=arxiv:1706.03762"
```

**Required:** `id` (`arxiv:`, `doi:`, `pmid:`, `pmcid:` or `openalex:` and the ID, or a link).

**Options:** `query` (search inside the paper), `limit` (passages, default 5, max 20).

Returns `paper`, `query`, `full_text`, `full_text_url` and `passages` (`[{text, score}]`).

### GET /papers/related

**Required:** `id`.

**Options:** `mode` (`similar`, `citations`, `references`; default `similar`), `query`, `limit` (default 10, max 50).

Returns `paper_id`, `mode`, `results` and `total`.

**Errors:** 404 `resource_not_found`, 422 `validation_error`, 502 `search_failed`.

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

**Page outputs:** `links`, `images`, `emails`, `phone_numbers`, `page_metadata`, `parse_rules`, `include_links` and `include_images`, as in [`/scrape`](scraping.md#page-outputs). Relative addresses become absolute only when `url` is set.

```bash
curl -X POST http://localhost:8000/parse \
  -H 'Content-Type: application/json' \
  -d '{"html": "<h1>Hi</h1><a href=\"/a\">A</a>", "url": "https://example.com/", "links": true, "parse_rules": {"title": "h1"}}'
```

Returns `success`, `markdown`/`html`/`text`/`json_data`/`csv_data`/`xml_data` (per requested format), `title`, `warnings`, `error`, and the requested page outputs (`parse_rules` in `parsed`).

## POST /parse/file

Convert an uploaded file: PDF, Office, OpenDocument, e-book, e-mail, notebook, spreadsheet, image or text. See [Documents](documents.md).

```bash
curl -X POST http://localhost:8000/parse/file -F file=@report.pdf -F formats=markdown -F pages=1-5
```

**Form fields:** `file` (required), `formats`, `pages`, `ocr` (`off`, `local`, `auto`, `force`; default `auto`), `include_pages`, `only_main_content`.

Returns the fields of `/parse` for each format, plus `document` with the format, page counts and metadata of the file.

**Errors:** 413 `validation_error`, 415 or 501 `unsupported_document`, 422 `document_unreadable` or `validation_error`, 504 `timeout`.

### GET /parse/formats

What this server can convert: `formats` (`[{format, extensions, mime_types, available, reason}]`), `ocr` (`{local, llm, languages, max_pages}`), `max_upload_bytes` and `max_pages`.

---

## POST /product

Read the product of a shop page from its structured data, without a language model. See [Product and site data](site-data.md#product).

```bash
curl -X POST http://localhost:8000/product \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://scrapeme.live/shop/Bulbasaur/"}'
```

**Required:** `url`.

**Options:** `wait_for_js`, `timeout` (ms, default 30000, max 120000), `headers`, `cookies`.

Returns `url`, `is_product_page`, `product`, `sources` (where each field was found), `reason` (why it is not a product page) and `warnings`.

**Errors:** 400 `validation_error` (private address), 403 `robots_blocked`, 404 `resource_not_found`, 502 `fetch_failed`, 504 `timeout`.

---

## POST /extract/site

Read a known public page, such as a package, app, question or post, as structured fields. See [Known sites](site-data.md#known-sites).

```bash
curl -X POST http://localhost:8000/extract/site \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://pypi.org/project/requests/"}'
```

**Required:** `url`.

**Options:** `parser` (default: the best match), `limit` (list items, default 50, max 500).

Returns `url`, `parser` and `data`.

**Errors:** 404 `resource_not_found`, 422 `validation_error` (no parser handles the URL), 429 `rate_limited`, 502 `fetch_failed` or `extraction_failed`, 504 `timeout`.

### GET /extract/sites

List the parsers: `count` and `parsers` (`[{name, description, example}]`).

---

## POST /brand

Read a brand's name, logos, colors, fonts, social profiles and contact details from its website. See [Brand and style guide](brand.md).

```bash
curl -X POST http://localhost:8000/brand \
  -H 'Content-Type: application/json' \
  -d '{"domain": "python.org"}'
```

**Required:** exactly one of `domain`, `url` or `email`.

**Options:** `timeout` (ms, default 60000, 5000 to 120000), `cache_ttl` (seconds, `0` skips the cache).

Returns `domain`, `url`, `method`, `name`, `description`, `slogan`, `language`, `industry`, `logos`, `social_image`, `colors`, `fonts`, `socials`, `contacts`, `address`, `links`, `warnings` and `cache_hit`.

## POST /styleguide

Measure a page's design. **Required:** exactly one of `domain` or `url`. The options are those of `/brand`.

```bash
curl -X POST http://localhost:8000/styleguide \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.python.org/"}'
```

Returns `domain`, `url`, `method`, `mode`, `typography`, `colors`, `spacing`, `radii`, `shadows`, `fonts`, `components`, `warnings` and `cache_hit`.

## GET /logo/{domain}

The best logo of a site as image bytes. Query params: `type` (`logo` or `icon`), `background` (`light` or `dark`, default `light`).

```bash
curl "http://localhost:8000/logo/python.org?background=dark" -o logo.png
```

**Errors of all three:** 400 `validation_error` (private address), 403 `robots_blocked`, 422 `validation_error`, 502 `fetch_failed`, 504 `timeout`. `/logo` returns 404 `resource_not_found` when the site has no usable logo.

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

Discover the URLs of a site from its sitemap or, when there is none, from the links of the page.

```bash
curl -X POST http://localhost:8000/map \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "sitemap": "include", "include_path_patterns": ["^/blog/"], "include_metadata": true}'
```

**Required:** `url`.

**Options:** `include_subdomains` (default false), `limit` (default 5000, max 10000), `search` (sort URLs by relevance to this text), `sitemap` (`include` for sitemap and page links together, `skip` for page links only, `only` for the sitemap only), `include_path_patterns`, `exclude_path_patterns`, `ignore_query_parameters` (each path once, without query strings), `include_metadata`.

Returns `urls`, `total`, `source` (`sitemap`, `crawl` for page links, or `sitemap+crawl`) and, with `search`, `scores`.

`include_metadata` adds `links` (`[{url, title, description, lastmod}]`) in the order of `urls`. It reports what the sitemap, the links and the [content index](index-search.md) already know. Pages are not fetched for it, so many fields can be `null`.

**Errors:** 400 `validation_error` (private address), 422 `validation_error` (a path pattern is not valid or too slow), 502 `fetch_failed`.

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

- **POST /schedule** - Body: `url` and `cron` (for example `*/30 * * * *`), plus `max_pages`, `max_depth`, `formats`, `strategy`, `webhook_url`. A schedule is skipped while its previous crawl still runs.
- **GET /schedules** - List all.
- **GET /schedule/{schedule_id}** - Show one.
- **DELETE /schedule/{schedule_id}** - Delete one.

---

## Monitors

Watch a page, a sitemap, extracted fields or a web search, and record what changed. Needs Redis and a running worker. See [Monitors](monitors.md).

- **POST /monitors** - Body: `name` and `target`, plus `schedule`, `goal`, `webhook_url`. Returns 201. Accepts an `Idempotency-Key`.
- **GET /monitors** - List. Query params: `status`, `target_type`, `page`, `limit` (default 25, max 100).
- **GET /monitors/{monitor_id}** - Show one. Query param: `include_snapshot`.
- **PATCH /monitors/{monitor_id}** - Change, pause or resume one.
- **DELETE /monitors/{monitor_id}** - Delete one with its history.
- **POST /monitors/{monitor_id}/run** - Run it now. Returns 202 with the run.
- **GET /monitors/{monitor_id}/runs** - Its runs. Query params: `page`, `limit`.
- **GET /monitors/{monitor_id}/runs/{run_id}** - One run.
- **GET /monitors/{monitor_id}/changes** - Its changes with their details. Query params: `page`, `limit`.

```bash
curl -X POST http://localhost:8000/monitors \
  -H 'Content-Type: application/json' \
  -d '{"name": "Changelog", "target": {"type": "page", "url": "https://example.com/changelog"}, "schedule": {"interval_minutes": 60}}'
```

**Errors:** 400 `validation_error` (private address), 404 `resource_not_found`, 409 `validation_error` (`PAWGRAB_MONITORS_MAX` reached), 422 `validation_error`, 503 `queue_unavailable`.

---

## API keys

Keys with their own scopes, domains and limits. All three need the admin key. See [API keys and activity](access.md).

- **POST /keys** - Body: `name`, plus `scopes`, `allowed_domains`, `blocked_domains`, `rate_limit_rpm`, `max_concurrency`, `expires_in_days`. Returns 201 with the `key`, which is shown only once, and its `webhook_secret`.
- **GET /keys** - List without the keys themselves, plus `available_scopes`.
- **DELETE /keys/{key_id}** - Revoke at once.

```bash
curl -X POST http://localhost:8000/keys \
  -H "Authorization: Bearer $PAWGRAB_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name": "ci", "scopes": ["scrape"], "allowed_domains": ["example.com"], "expires_in_days": 30}'
```

**Errors:** 403 `insufficient_scope` (not the admin key), 404 `resource_not_found`, 409 `validation_error` (the server has no `PAWGRAB_API_KEY`, or 1000 keys exist), 422 `validation_error`, 503 `queue_unavailable`.

---

## Activity

- **GET /activity** - The last 2000 requests, newest first. Query params: `key_id`, `endpoint`, `host`, `status`, `errors_only`, `tag`, `page`, `limit` (default 50, max 200). Label requests with the header `X-Pawgrab-Tags`.
- **GET /queue/status** - `worker_running`, `waiting` and `jobs` by type and status.

A managed key sees only its own requests and jobs. See [Activity log](access.md#activity-log).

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
