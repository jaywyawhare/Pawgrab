# Crawling Guide

## Starting a Crawl

```bash
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://docs.example.com",
    "max_pages": 50,
    "max_depth": 3,
    "formats": ["markdown"]
  }'
```

Response (HTTP 202):

```json
{
  "job_id": "a1b2c3d4e5f6",
  "status": "queued",
  "url": "https://docs.example.com/"
}
```

A crawl needs Redis and a running worker (`arq pawgrab.queue.worker.WorkerSettings`). Without a worker it stays `queued`.

## Crawl Strategies

### BFS (Breadth-First Search)

The default. Crawls level by level: all links at depth 1 before depth 2.

```json
{"url": "https://example.com", "strategy": "bfs"}
```

Use it to cover a whole site.

### DFS (Depth-First Search)

Follows links deep before backtracking.

```json
{"url": "https://example.com", "strategy": "dfs"}
```

Use it for deep hierarchies such as documentation.

### BestFirst

Visits the pages that match the `keywords` best first.

```json
{
  "url": "https://example.com",
  "strategy": "best_first",
  "keywords": ["python", "api", "tutorial"]
}
```

Use it to find specific content.

## URL Filtering

Path patterns are regular expressions, matched anywhere in the path unless they start with `^`:

```json
{
  "url": "https://example.com",
  "allowed_domains": ["example.com", "docs.example.com"],
  "blocked_domains": ["ads.example.com"],
  "include_path_patterns": ["^/docs/", "^/blog/"],
  "exclude_path_patterns": ["^/admin/", "^/login"]
}
```

`allowed_domains` and `blocked_domains` match the exact host apart from `www.`, so list each subdomain. A list takes at most 50 path patterns of 500 characters each, and one that is not valid or repeats too much is refused with `422`. Links longer than 2083 characters are ignored.

## Options for Every Page

`scrape_options` takes the options of [`/scrape`](scraping.md) except `url`, and applies them to each page of a crawl or batch: selectors, page outputs, browser options, `actions`, `document` and so on.

```bash
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://example.com",
    "max_pages": 50,
    "scrape_options": {"css_selector": "main", "links": true, "block_popups": true, "formats": ["markdown", "html"]}
  }'
```

- `formats` inside `scrape_options` replaces the outer one.
- In a crawl, cookies, `session_id` and credential headers go only to the site of the start URL. In a batch they go to every listed URL.
- A crawl always fetches fresh pages, so `cache_ttl` has no effect there. It works in a batch.
- `summary`, `question` and `highlights` need a language model and make one call per page.
- Screenshots, PDFs, actions and browser options need a browser in the worker. Without one, every page fails.

To crawl as a signed-in user, pass the name of a [browser profile](browser-sessions.md#profiles) as `profile`.

## Sitemap

| `sitemap` | Pages |
|---|---|
| not set | Follows links, and reads the sitemap only when the start page has none |
| `include` | Follows links and also crawls the pages of the sitemap |
| `skip` | Follows links and never reads the sitemap |
| `only` | Crawls just the pages of the sitemap and follows no links. The start URL is included only if it is listed |

## Duplicates

A page is crawled once. Tracking parameters, `www.`, a trailing slash and the scheme never make a URL a different page. Two options go further:

- `ignore_query_parameters`: URLs that differ only in their query string are one page
- `dedupe_similar_urls`: so are URLs that differ in an index file name, repeated slashes, letter case or a session ID

## Speed and Limits

| Option | Description |
|---|---|
| `max_pages` | Pages to crawl, 10 by default and at most `PAWGRAB_CRAWL_MAX_PAGES` (10,000) |
| `max_depth` | Link depth from the start URL, 3 by default and at most 10 |
| `max_concurrency` | Pages fetched at once, 1 to 100 and never above `PAWGRAB_MAX_CONCURRENCY`. Without it a crawl uses 3 |
| `delay` | Seconds between page starts, 0 to 60. One page at a time unless `max_concurrency` is set |
| `max_duration` | Seconds after which the crawl ends with the pages it has, at least 10 and never above `PAWGRAB_MAX_JOB_DURATION` (6 hours) |

A `Crawl-delay` in `robots.txt` is obeyed, up to 30 seconds and one page at a time, unless your `delay` is longer.

When a limit ends a crawl early, `stop_reason` says which: `max_pages`, `max_duration` or `result_size` (the stored results passed `PAWGRAB_MAX_JOB_RESULT_BYTES`, 100 MiB by default). Such a crawl can be [continued](#resume-a-crawl) with higher limits. Results are kept in Redis, and the Redis of the Compose file is limited to 256 MB, so download large jobs soon or raise that limit.

## Describe the Crawl in Words

With a [language model](configuration.md#language-models), `prompt` turns a description into settings. `POST /crawl/preview` shows them without crawling:

```bash
curl -X POST http://localhost:8000/crawl/preview \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "prompt": "only the blog posts, skip tag pages"}'
```

```json
{
  "success": true,
  "url": "https://example.com/",
  "settings": {"include_path_patterns": ["^/blog/"], "exclude_path_patterns": ["^/blog/tag/"], "sitemap": "include"}
}
```

The example shows the shape and leaves out the fields that are `null`. The model can set `include_path_patterns`, `exclude_path_patterns`, `max_pages`, `max_depth`, `sitemap`, `ignore_query_parameters`, `strategy`, `keywords` and `delay`.

`POST /crawl` accepts the same `prompt` (up to 2000 characters). The settings it used are in `settings` of the response, and fields you send yourself win over them. Without a language model both answer `503`.

## Polling for Results

```bash
curl "http://localhost:8000/crawl/a1b2c3d4e5f6?page=1&limit=50"
```

Response:

```json
{
  "job_id": "a1b2c3d4e5f6",
  "status": "completed",
  "pages_scraped": 42,
  "total_pages": 42,
  "results": [
    {"url": "https://example.com/page-1", "markdown": "...", "metadata": {...}},
    ...
  ],
  "page": 1,
  "limit": 50,
  "total_results": 42,
  "has_next": false
}
```

Status progression: `queued` → `in_progress` → `completed` | `failed` | `cancelled`. Stop a crawl with `DELETE /crawl/{job_id}`.

`GET /crawl/active` lists the crawls that are queued or running, with `pages_scraped` and `max_pages`.

### Failed pages

`error_count` tells how many pages failed or were refused. The list has the reason for each, pages blocked by `robots.txt` included:

```bash
curl "http://localhost:8000/crawl/a1b2c3d4e5f6/errors?page=1&limit=100"
```

```json
{
  "job_id": "a1b2c3d4e5f6",
  "status": "completed",
  "errors": [
    {"url": "https://example.com/private", "error": "Blocked by robots.txt", "code": "robots_blocked", "status_code": null, "at": 1790000000}
  ],
  "total": 1,
  "page": 1,
  "limit": 100,
  "has_next": false
}
```

The first 10,000 errors of a job are kept.

### Download everything

```bash
curl -o pages.ndjson "http://localhost:8000/crawl/a1b2c3d4e5f6/download"
```

The file is NDJSON: one page per line, in the same form as in `results`. It also works while the job runs and then holds the results so far. The `X-Total-Results` and `X-Job-Status` headers tell how many there are and whether the job has ended.

Batches have the same two endpoints: `/batch/{job_id}/errors` and `/batch/{job_id}/download`, and the same under `/batch/extract/{job_id}`.

## SSE Streaming

Follow a crawl as it runs:

```bash
curl -N "http://localhost:8000/crawl/a1b2c3d4e5f6/stream"
```

Each page sends a `page_scraped` or `error` event, and the stream ends with `completed`, `failed` or `cancelled`. Heartbeat comments (`: heartbeat`) are sent about every 15 seconds so that reverse proxies keep the connection open.

## Idempotency

Send an idempotency key to retry a crawl request safely:

```bash
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-unique-crawl-key' \
  -d '{"url": "https://example.com", "max_pages": 20}'
```

A repeated key returns the original response with the header `X-Idempotency-Replay: true`. Keys expire after 24 hours.

## Webhooks

`webhook_url` gets a request when a crawl or batch ends. It carries the job's ID, status and page counts, not the pages. With `webhook_events` you also get an event when the job starts and one with the content of each page. See [Webhooks](webhooks.md).

```json
{
  "url": "https://example.com",
  "max_pages": 100,
  "webhook_url": "https://your-api.com/crawl-complete",
  "webhook_events": ["started", "page", "completed", "failed", "cancelled"]
}
```

## Crash Recovery

Crawl state is checkpointed to Redis every 10 pages, less often in large crawls. A job that takes longer than `PAWGRAB_WORKER_JOB_TIMEOUT` continues in a new run as long as it makes progress, up to `PAWGRAB_MAX_JOB_DURATION`. If a worker is stopped or killed, another one continues its crawls from the last checkpoint. After a kill this takes as long as `PAWGRAB_WORKER_JOB_TIMEOUT`, because the queue first has to be sure that the old worker is gone.

A job that lost its worker on the last of five tries becomes `failed` about a minute later. A running worker then also sends its webhook and adds it to `GET /dead-letters`.

A batch that loses its worker continues with the URLs that are not done yet.

### Resume a crawl

Use `resume_job_id` to continue a failed or cancelled crawl, one that a limit stopped, or one whose worker died a minute ago without waiting for the retry:

```json
{
  "url": "https://example.com",
  "resume_job_id": "a1b2c3d4e5f6",
  "max_pages": 200
}
```

`scrape_options`, `sitemap`, the duplicate options, `delay`, `max_concurrency` and `max_duration` are remembered when `url` is on the same site as before. Send everything else again: `max_pages`, `max_depth`, `formats`, `strategy`, `keywords`, `profile`, path patterns and domain lists, also those that came from a `prompt`. `max_duration` starts over. The job keeps its webhook.

## Batch Scraping

Scrape multiple URLs in parallel:

```bash
curl -X POST http://localhost:8000/batch/scrape \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-batch-key' \
  -d '{
    "urls": [
      "https://example.com/page-1",
      "https://example.com/page-2",
      "https://example.com/page-3"
    ],
    "formats": ["markdown"],
    "wait_for_js": true
  }'
```

A batch takes up to `PAWGRAB_BATCH_MAX_URLS` URLs (10,000 by default). Poll, download and read errors the same way as for crawls. `scrape_options`, `max_concurrency` and `webhook_events` work as above; fields in `scrape_options` win over the outer `formats`, `include_metadata` and `wait_for_js`.

One malformed URL refuses the whole batch, unless you set `ignore_invalid_urls`:

```bash
curl -X POST http://localhost:8000/batch/scrape \
  -H 'Content-Type: application/json' \
  -d '{"urls": ["https://example.com", "not a url"], "ignore_invalid_urls": true}'
```

```json
{
  "job_id": "a1b2c3d4e5f6",
  "status": "queued",
  "total_urls": 1,
  "invalid_urls": [{"url": "not a url", "error": "Input should be a valid URL, relative URL without a base"}]
}
```

If no URL is valid, the answer is `422`. A batch whose results pass `PAWGRAB_MAX_JOB_RESULT_BYTES` becomes `failed` and keeps the results so far.

`POST /batch/extract` still takes at most 100 URLs.

Stop a batch with `DELETE /batch/{job_id}`, or `DELETE /batch/extract/{job_id}` for an extraction. Pages in progress are dropped and finished results are kept.

## Schedules

`POST /schedule` runs a crawl on a cron schedule. It takes `max_pages`, `max_depth`, `formats`, `strategy` and `webhook_url`, but not `scrape_options` or the other options above:

```json
{
  "url": "https://example.com",
  "cron": "0 6 * * *",
  "max_pages": 20
}
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `PAWGRAB_WORKER_MAX_JOBS` | 5 | Jobs one worker runs at once |
| `PAWGRAB_WORKER_JOB_TIMEOUT` | 600 | Seconds one run of a job may take |
| `PAWGRAB_MAX_JOB_DURATION` | 21600 | Seconds after which any job ends, over all its runs |
| `PAWGRAB_MAX_JOB_RESULT_BYTES` | 104857600 | Bytes of results kept for one job |
| `PAWGRAB_CRAWL_MAX_PAGES` | 10000 | Largest `max_pages` |
| `PAWGRAB_BATCH_MAX_URLS` | 10000 | Most URLs in a batch scrape |
| `PAWGRAB_MAX_CONCURRENCY` | 10 | Pages one worker scrapes at once, over all its jobs |
| `PAWGRAB_CHECKPOINT_INTERVAL` | 10 | Pages between checkpoints |
| `PAWGRAB_JOB_TTL_SECONDS` | 14400 | Seconds that results are kept |
| `PAWGRAB_REDIS_URL` | `redis://localhost:6379/0` | Redis connection |
