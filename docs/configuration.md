# Configuration

Pawgrab reads environment variables that start with `PAWGRAB_`. It also reads a `.env` file in the folder it is started from; real environment variables win. `.env.example` lists every option with its default.

## Server

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_HOST` | `0.0.0.0` | Address `pawgrab serve` listens on. |
| `PAWGRAB_PORT` | `8000` | Port `pawgrab serve` listens on. |
| `PAWGRAB_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`. `debug` prints readable lines instead of JSON. |
| `PAWGRAB_API_KEY` | empty | Key clients send as `Authorization: Bearer <key>`. Empty means no authentication. |
| `PAWGRAB_ALLOW_UNAUTHENTICATED` | `false` | Set to `true` to confirm that running without a key is intended. The Docker image needs either this or an API key to start. |
| `PAWGRAB_CORS_ALLOW_ORIGINS` | empty | Comma-separated browser origins that may call the API. Empty means none. |
| `PAWGRAB_TRUSTED_PROXY_IPS` | empty | Comma-separated addresses or CIDR ranges of your reverse proxies. Only their `X-Forwarded-For` header is believed. Set it behind nginx or a load balancer, or every client shares one rate limit. |
| `PAWGRAB_MAX_REQUEST_BODY_BYTES` | `26214400` | Largest accepted request body (25 MiB). Larger requests get `413`. |
| `PAWGRAB_MAX_TIMEOUT` | `120000` | Longest time in milliseconds a single fetch may take. |
| `PAWGRAB_SSE_MAX_DURATION` | `3600` | Seconds a `/crawl/{job_id}/stream` connection may stay open. |

## Rate limits

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_API_RATE_LIMIT_RPM` | `600` | Requests per minute for each API client, by API key, or by address without a valid key. `/health`, `/status`, `/metrics` and the docs pages do not count. |
| `PAWGRAB_API_RATE_LIMITS` | empty | JSON object that overrides the limit for particular keys, for example `{"key-a": 1200}`. |
| `PAWGRAB_RATE_LIMIT_RPM` | `60` | Requests per minute sent to any one website. |

## Fetch safety

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_RESPECT_ROBOTS` | `true` | Obey `robots.txt`. |
| `PAWGRAB_ROBOTS_CACHE_TTL` | `3600` | Seconds a `robots.txt` file is cached. |
| `PAWGRAB_ROBOTS_FETCH_TIMEOUT` | `10` | Seconds to wait for a `robots.txt` file. |
| `PAWGRAB_ROBOTS_FAIL_CLOSED` | `false` | Refuse to scrape when `robots.txt` cannot be read, instead of allowing it. |
| `PAWGRAB_SSRF_PROTECTION` | `true` | Block URLs that point to private, loopback or cloud metadata addresses. |
| `PAWGRAB_ALLOW_PRIVATE_URLS` | `false` | Allow private addresses. Turn on only when every API client may reach your internal network. |
| `PAWGRAB_MAX_REDIRECTS` | `10` | Redirects followed for one request. |
| `PAWGRAB_ALLOW_INSECURE_SSL` | `false` | Let requests skip TLS certificate checks. |

## Redis and jobs

Redis is needed for crawls, batches, schedules, sessions and idempotency keys. Plain scrapes work without it.

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL. |
| `PAWGRAB_REDIS_OPERATION_TIMEOUT` | `5.0` | Seconds to wait for one Redis operation. |
| `PAWGRAB_WORKER_MAX_JOBS` | `5` | Jobs one worker process runs at the same time. |
| `PAWGRAB_WORKER_JOB_TIMEOUT` | `600` | Seconds a job may run. |
| `PAWGRAB_MAX_CONCURRENCY` | `10` | Pages one worker process scrapes at the same time, over all its crawl and batch jobs. A single crawl never uses more than 3. |
| `PAWGRAB_MIN_CONCURRENCY` | `1` | Pages it still scrapes at the same time when memory is short. |
| `PAWGRAB_MEMORY_THRESHOLD_PERCENT` | `85.0` | Memory use, of the machine or of the container's limit, above which the worker lowers that number step by step. It rises again 10 points below. |
| `PAWGRAB_CHECKPOINT_INTERVAL` | `10` | Pages between crawl checkpoints, used to resume a crawl. |
| `PAWGRAB_JOB_TTL_SECONDS` | `14400` | Seconds that jobs and their results are kept. |
| `PAWGRAB_WEBHOOK_TIMEOUT` | `15` | Seconds to wait for a webhook receiver. |
| `PAWGRAB_WEBHOOK_RETRIES` | `3` | Retries for a failed webhook. |
| `PAWGRAB_WEBHOOK_SECRET` | empty | [Signs webhooks](api.md#webhooks) with HMAC-SHA256. Empty means unsigned. |
| `PAWGRAB_SITEMAP_FETCH_TIMEOUT` | `15` | Seconds to wait for a sitemap. |

## Cache, monitoring and index

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_CACHE_TTL` | `0` | Seconds a scrape result is reused. `0` turns the cache off; a request can set its own `cache_ttl`. |
| `PAWGRAB_MONITOR_TTL` | `86400` | Seconds the previous version of a monitored page is kept for comparison. `0` keeps it forever. |
| `PAWGRAB_INDEX_ENABLED` | `true` | Save scraped pages so that `/index/search` can find them. |
| `PAWGRAB_INDEX_TTL` | `604800` | Seconds a page stays in the index. |
| `PAWGRAB_INDEX_MAX_ENTRIES` | `10000` | Most pages kept in the index. |

## Browser

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_BROWSER_POOL_SIZE` | `5` | Browser pages open at the same time. |
| `PAWGRAB_BROWSER_TYPE` | `chromium` | `chromium`, `firefox` or `webkit`. |
| `PAWGRAB_BROWSER_CHANNEL` | `chromium` | `chromium` uses the full build with the new headless mode, `chrome` an installed Google Chrome, empty the Playwright default. |
| `PAWGRAB_BROWSER_CDP_URL` | empty | CDP endpoint of a Chromium you run yourself. Empty means launch one locally. The remote browser keeps its own flags and proxy; per-request proxies cannot be applied to it. Private addresses are only partly blocked in it, so isolate its network. |
| `PAWGRAB_BROWSER_CDP_TIMEOUT_MS` | `30000` | Milliseconds to wait for that connection. |
| `PAWGRAB_BROWSER_STANDBY_RECYCLE` | `true` | Prepare a replacement browser before the old one is recycled. |
| `PAWGRAB_BROWSER_SESSION_PROFILES` | `true` | Keep a persistent browser profile for each scraping session. |
| `PAWGRAB_BROWSER_MAX_SESSIONS` | `50` | Session profiles kept open. The least recently used one is closed first, and any idle for 30 minutes is closed. |
| `PAWGRAB_BROWSER_TRACE_ENABLED` | `false` | Record a Playwright trace for every browser fetch. |
| `PAWGRAB_LIVE_SESSION_TTL` | `300` | Seconds an idle live `/interact` session stays open. |
| `PAWGRAB_LIVE_SESSION_MAX` | `20` | Live sessions open at the same time. |

## Anti-bot

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_STEALTH_MODE` | `true` | Hide common signs of browser automation. |
| `PAWGRAB_SOLVE_CLOUDFLARE` | `true` | Try to pass Cloudflare challenge pages. |
| `PAWGRAB_MAX_CHALLENGE_RETRIES` | `3` | Attempts to pass a challenge page. |
| `PAWGRAB_FETCH_ESCALATION_RETRY` | `true` | Retry a blocked fetch once with a new TLS identity, the premium proxies and a browser. |
| `PAWGRAB_IMPERSONATE` | empty | Fixed curl_cffi browser identity, for example `chrome124`. Empty picks one automatically. |
| `PAWGRAB_FINGERPRINT_PLATFORM` | `macos` | `macos` (Safari identity) or `windows` (Chrome identity). |
| `PAWGRAB_FINGERPRINT_SEED` | `0` | `0` gives every browser context a new fingerprint; any other number pins one. |
| `PAWGRAB_SESSION_WARMING` | `true` | Visit the site root before a deep link to collect its cookies. |
| `PAWGRAB_HUMANIZE_INTERACTIONS` | `true` | Use human-like mouse movement and typing. |
| `PAWGRAB_GEOIP_COHERENCE` | `true` | Match browser timezone and language to the proxy location. |
| `PAWGRAB_GEOIP_TIMEOUT_SECONDS` | `5.0` | Seconds to wait for the proxy location lookup. |
| `PAWGRAB_CAPTCHA_PROVIDER` | empty | `2captcha` or `capsolver`. Empty turns CAPTCHA solving off. |
| `PAWGRAB_CAPTCHA_API_KEY` | empty | Key for that service. |
| `PAWGRAB_HTTP3` | `false` | Use HTTP/3 only. Sites without HTTP/3 will fail. |
| `PAWGRAB_SCHOLARLY_FALLBACK` | `true` | When a DOI page is blocked, return the open Crossref or OpenAlex record, marked in `metadata.content_source`. |

## Proxies

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_PROXY_URL` | empty | A single proxy. |
| `PAWGRAB_PROXY_URLS` | empty | Comma-separated proxies to rotate. |
| `PAWGRAB_PROXY_URLS_PREMIUM` | empty | Residential or mobile proxies, used only when a site blocks the standard ones. |
| `PAWGRAB_PROXY_ROTATION_POLICY` | `round_robin` | `round_robin`, `random` or `least_used`. |
| `PAWGRAB_PROXY_HEALTH_CHECK` | `true` | Check proxies in the background. |
| `PAWGRAB_PROXY_HEALTH_CHECK_INTERVAL` | `300` | Seconds between checks. |
| `PAWGRAB_PROXY_OFFER_LIMIT` | `25` | Uses before a proxy is rested so the others get a turn. |
| `PAWGRAB_PROXY_EVICT_AFTER_FAILURES` | `3` | Failures before a proxy is taken out of rotation. |
| `PAWGRAB_PROXY_BACKOFF_SECONDS` | `60` | Seconds before a failed proxy is tried again. |

## Search

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_SEARCH_PROVIDER` | `duckduckgo` | `duckduckgo`, `bing`, `brave`, `mojeek`, `yahoo`, `startpage`, `google`, or `auto` to combine engines. If you leave it unset and DuckDuckGo returns nothing, other engines are tried; an engine you set is never replaced. |
| `PAWGRAB_SEARCH_ENGINE_TIMEOUT` | `12.0` | Seconds to wait for one search engine. |
| `PAWGRAB_SEARCH_INSTANT_ANSWERS` | `true` | Include instant answers in search results. |
| `PAWGRAB_GOOGLE_SEARCH_API_KEY` | empty | Google Programmable Search key, for `google`. |
| `PAWGRAB_GOOGLE_SEARCH_CX` | empty | Google Programmable Search engine ID, for `google`. |

## Language models

Needed for `/agent`, the `llm` extraction strategy, and prompts in `/scrape/{id}/interact`.

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_LLM_PROVIDER` | `openai` | `openai`, `anthropic`, `gemini` or `ollama`. |
| `PAWGRAB_LLM_FALLBACK_PROVIDER` | empty | Provider to use when the first one fails. |
| `PAWGRAB_LLM_MAX_RETRIES` | `2` | Retries for a failed model call. |
| `PAWGRAB_LLM_MAX_OUTPUT_TOKENS` | `4096` | Token limit for one model reply. |
| `PAWGRAB_OPENAI_API_KEY` | empty | OpenAI key. |
| `PAWGRAB_OPENAI_BASE_URL` | empty | OpenAI-compatible endpoint such as LM Studio or vLLM. Empty means api.openai.com. |
| `PAWGRAB_OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model. |
| `PAWGRAB_ANTHROPIC_API_KEY` | empty | Anthropic key. |
| `PAWGRAB_ANTHROPIC_MODEL` | `claude-sonnet-5-6` | Anthropic model. |
| `PAWGRAB_GEMINI_API_KEY` | empty | Gemini key. |
| `PAWGRAB_GEMINI_MODEL` | `gemini-3.8-flash` | Gemini model. |
| `PAWGRAB_OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama address. |
| `PAWGRAB_OLLAMA_MODEL` | `llama3` | Ollama model. |
| `PAWGRAB_AGENT_DEFAULT_EFFORT` | `medium` | Effort used when a request does not set one: `low`, `medium` or `high`. |
| `PAWGRAB_AGENT_STEPS_LOW` | `3` | Most agent steps at low effort. |
| `PAWGRAB_AGENT_STEPS_MEDIUM` | `8` | Most agent steps at medium effort. |
| `PAWGRAB_AGENT_STEPS_HIGH` | `20` | Most agent steps at high effort. |
| `PAWGRAB_AGENT_TOKEN_CAP` | `120000` | Token budget for one agent request. |

## Storage

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_STORAGE_BACKEND` | empty | `filesystem` or `s3` to also save results, as described below. Empty means do not save. `s3` needs `pip install boto3`. |
| `PAWGRAB_STORAGE_PATH` | `./pawgrab_data` | Folder for `filesystem` storage. |
| `PAWGRAB_S3_BUCKET` | empty | S3 bucket. |
| `PAWGRAB_S3_PREFIX` | `pawgrab` | Prefix for S3 object names. |
| `PAWGRAB_S3_REGION` | `us-east-1` | S3 region. |
| `PAWGRAB_S3_ENDPOINT_URL` | empty | Endpoint for S3-compatible services such as MinIO. |
| `PAWGRAB_S3_ACCESS_KEY` | empty | S3 access key. Empty uses the usual AWS credential lookup. |
| `PAWGRAB_S3_SECRET_KEY` | empty | S3 secret key. |

Each successful result is saved as one JSON file with the content the API returned for the page, including screenshots:

| Folder | One file for |
|---|---|
| `scrape/` | Each scrape, also those made by `/search` and the Firecrawl routes. Results served from the cache are not saved again. |
| `crawl/`, `batch/`, `batch_extract/` | Each URL of a job. The name starts with the job ID. |

Not saved: scrapes that sent cookies, a session, page actions, a user name in the URL, or any header other than `Accept`, `Accept-Language`, `Referer` and `User-Agent`, because their pages may hold account data.

Saving happens in the background. If the storage fails or cannot keep up, results are skipped with a warning in the log and the scrape is not affected. Pawgrab never deletes saved files. The API and the worker each save their own results, so in containers mount the same volume into both.

## Plugins

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_PLUGINS` | empty | Comma-separated Python modules to load when the API and the worker start. |

Each module must be importable and have a class named `Plugin`. Its methods are named after the hooks they handle, and may be `async`:

```python
class Plugin:
    name = "redact-emails"

    def after_extract(self, *, url, response, **_):
        if response.markdown:
            response.markdown = EMAIL.sub("[email]", response.markdown)
```

| Hook | Arguments | When |
|---|---|---|
| `before_fetch` | `url` | Before the page is requested |
| `after_fetch` | `url`, `result` | The page was fetched. Changes to `result.html` are used from here on |
| `before_extract` | `url`, `html` | Before content is extracted, with embedded frames included |
| `after_extract` | `url`, `response` | The response is complete. Changes to it reach the caller |
| `on_error` | `url`, `error` | The scrape raised an error |

- Plugins run in the order they are listed, on every scrape, crawl page and batch page. `/batch/extract`, `/map`, `/parse` and live sessions do not run them.
- A plugin that fails is logged and skipped. The caller still gets the result, but it does not go into the cache or the content index.
- Results are cached after plugins have changed them, separately for each list of plugin names, and hooks do not run when a result comes from the cache. If a plugin has to see every request, or its output depends on more than the page, set `cacheable = False` in the class to turn the cache off.
- After changing what a plugin does, give it a new `name`, or results cached before are used until they expire.

## MCP

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_MCP_API_URL` | `http://localhost:8000` | API address that `pawgrab mcp` talks to. |

## Not used yet

The server reads these options, but nothing acts on them at the moment.

| Variable | Default | Description |
|---|---|---|
| `PAWGRAB_LLM_MAX_CHUNKS` | `20` | Most page chunks sent to the model for one extraction. |
