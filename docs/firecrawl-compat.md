# Firecrawl compatibility

Pawgrab answers Firecrawl's v2 API under `/v2`, so programs that use the official Firecrawl SDK can switch by changing only the API URL.

=== "Python"

    ```python
    from firecrawl import Firecrawl

    client = Firecrawl(api_key="your-pawgrab-key", api_url="http://localhost:8000")
    page = client.scrape("https://example.com", formats=["markdown", "links"])
    print(page.markdown)
    ```

=== "JavaScript"

    ```js
    import Firecrawl from "@mendable/firecrawl-js";

    const client = new Firecrawl({ apiKey: "your-pawgrab-key", apiUrl: "http://localhost:8000" });
    const page = await client.scrape("https://example.com", { formats: ["markdown", "links"] });
    ```

Use the value of `PAWGRAB_API_KEY` as the API key. If the server has no key, any text works.

An option that Pawgrab cannot follow is never dropped silently. It is either refused with an error that names it, or accepted with a note in the `warning` field of the result.

Rate limits, `robots.txt` and the block on private addresses apply as they do on the native routes. Crawls and batches need Redis and a running worker.

## Endpoints

| Endpoint | Supported |
|---|---|
| `POST /v2/scrape` | Yes |
| `POST /v2/crawl`, `GET /v2/crawl/{id}`, `DELETE /v2/crawl/{id}`, `GET /v2/crawl/{id}/errors` | Yes |
| `POST /v2/batch/scrape`, `GET /v2/batch/scrape/{id}`, `DELETE /v2/batch/scrape/{id}`, `GET /v2/batch/scrape/{id}/errors` | Yes |
| WebSocket on `/v2/crawl/{id}` and `/v2/batch/scrape/{id}` | Yes |
| `POST /v2/map` | Yes |
| `POST /v2/search` | Yes |
| Everything else, such as extract, agent, interact, monitors, credit usage, active crawls and Firecrawl's `/v1` API | No |

Unsupported `/v2` endpoints return `501` with the code `NOT_IMPLEMENTED`. For extraction and live pages, use Pawgrab's own [`/agent`](agent.md) and [`/scrape/live`](interact.md).

The SDK watchers work. They connect by WebSocket, with the API key as the subprotocol or in the `Authorization` header, and get each document as it is finished and the whole job at the end. If the connection drops they go on by polling.

## Scrape

### Formats

| Format | Notes |
|---|---|
| `markdown`, `html`, `rawHtml`, `images` | |
| `links` | `includeText` is supported |
| `screenshot`, `screenshot@fullPage` | `fullPage` is supported. The image is returned as a `data:` URL in PNG format, not as a link. `quality`, `viewport` and other formats are refused |
| `json` | `prompt` and `schema` are supported. Needs a language model |
| `summary`, `question`, `query` | Need a language model. `query` works only in its default free-form mode |

Other formats, such as `branding`, `changeTracking`, `attributes` and `audio`, are refused. If the server has no [language model](configuration.md#language-models), formats that need one are refused with `LLM_NOT_CONFIGURED`.

### Options

| Option | Behaviour |
|---|---|
| `onlyMainContent`, `includeTags`, `excludeTags`, `headers` | Supported |
| `waitFor` | 0 to 60,000 milliseconds, at most half of `timeout`, or a CSS selector |
| `timeout` | Capped at 120 seconds, or at `PAWGRAB_MAX_TIMEOUT` if that is lower, with a warning |
| `actions` | See below |
| `skipTlsVerification` | Refused unless the server sets `PAWGRAB_ALLOW_INSECURE_SSL=true` |
| `removeBase64Images` | Supported. With `false`, only images that survive content extraction are kept; `rawHtml` has all of them |
| `maxAge` | Every scrape is fresh, so any value is accepted |
| `storeInCache` | `false` gives a warning when the server's content index is on, because the page is still saved there |
| `proxy` | The server chooses the proxy. `stealth` and `enhanced` give a warning |
| `blockAds: false`, `fastMode: true` | No effect, with a warning |

Refused when set to anything but their default: `mobile`, `viewport`, `colorScheme`, `location`, `parsers`, `profile`, `minAge`, `onlyCleanContent`, `dismissCookies`, `dismissPopups`, `includeFrames`, `timeoutBehavior`, `lockdown`, `redactPII`, `webBotAuth`, `checkPromptInjection`, `useMock`, `alexandria`, `zeroDataRetention`, `threatProtection`, `auditMetadata`, `domainTools` and `toolDetail`. Unknown options are refused too.

### Actions

| Action | Notes |
|---|---|
| `wait` | `milliseconds` or `selector` |
| `click` | `selector`. `all: true` is refused |
| `write` | Types into the focused element, so click it first |
| `press` | `key` |
| `scroll` | `up` or `down`, with an amount in pixels, `viewport` or `max`. Scrolling inside an element is refused |
| `executeJavascript` | Runs, but its return value is not reported |

`screenshot`, `scrape` and `pdf` actions are refused. For a picture of the final page, ask for the `screenshot` format.

## Crawl

| Option | Behaviour |
|---|---|
| `limit` | At most 500 pages, which is also the default |
| `maxDiscoveryDepth` | At most 10, which is also the default |
| `includePaths`, `excludePaths` | Regular expressions on the path. The start page is always returned |
| `crawlEntireDomain` | Supported. Without it, the crawl stays below the start URL's path |
| `sitemap` | `include` or `skip`. Pages are found by following links, and the sitemap is read only if the start page has no links |
| `delay` | Accepted up to 0.3 seconds, because the crawler already waits about that long between pages. Larger values are refused |
| `maxConcurrency` | Not applied, with a warning if it is lower than the server's own number |
| `scrapeOptions` | Only `markdown` and `html` with default options, see below |

Refused: `prompt`, `webhook`, `allowExternalLinks`, `allowSubdomains`, `ignoreQueryParameters`, `ignoreRobotsTxt`, `robotsUserAgent`, `regexOnFullURL` and `deduplicateSimilarURLs: false`. Pawgrab's own [`/crawl`](crawling.md) supports webhooks, with a different payload.

Crawl and batch jobs return Markdown and HTML with default settings. Other formats and options such as `actions`, `headers`, `includeTags` or `onlyMainContent: false` are refused there; use `/v2/scrape` for them. A `timeout` is accepted with a warning, because jobs use the server's own.

## Batch scrape

A batch takes at most 100 URLs. `ignoreInvalidURLs` is supported, and refused URLs are listed in `invalidURLs`. Private addresses count as invalid. `webhook` and `appendToId` are refused.

## Map

| Option | Behaviour |
|---|---|
| `search` | Sorts links by relevance |
| `limit` | At most 10,000 |
| `includeSubdomains`, `ignoreQueryParameters`, `filterByPath`, `timeout` | Supported |
| `sitemap` | `include` or `only`. `skip` is refused |
| `ignoreCache` | Accepted, because maps are never cached |

Links have only a `url`, without a title or description. If the site has no sitemap, only the links on the given page are listed, with a warning. `location`, `headers` and `allowExternalLinks` are refused.

## Search

| Option | Behaviour |
|---|---|
| `limit` | Up to 100. A warning says when fewer results were found |
| `sources` | `web`, `news` and `images` |
| `includeDomains`, `excludeDomains`, `country`, `lang`, `safe`, `timeout` | Supported |
| `tbs` | `qdr:d`, `qdr:w`, `qdr:m` and `qdr:y`. Other values are refused |
| `scrapeOptions` | Everything `/v2/scrape` supports. Applies to web and news results. A page that fails keeps its search result, with a warning |
| `highlights` | No effect, with a warning |

`location`, `categories`, `date`, `filter`, `enterprise`, `enrichment` and `asyncScraping` are refused.

## Results

- `creditsUsed` is always 0.
- Results of a job are kept for four hours by default (`PAWGRAB_JOB_TTL_SECONDS`).
- A crawl cannot know how many pages it will find, so `total` equals `completed` while it runs.
- `robotsBlocked` lists only pages that were tried. Links skipped because of `robots.txt` are not recorded.
- `metadata` holds the title, description, language, author, favicon, dates and the common Open Graph fields, not every tag on the page.

## Errors

Errors have Firecrawl's shape: `success`, `error`, `code` and sometimes `details`.

| Status | Code | Meaning |
|---|---|---|
| 400 | `BAD_REQUEST` | Invalid or unsupported option, or a private address |
| 400 | `LLM_NOT_CONFIGURED` | The format needs a language model |
| 401 | `invalid_api_key` | Missing or wrong key |
| 403 | `robots_blocked` | Blocked by `robots.txt` |
| 404 | `resource_not_found` | Unknown or expired job |
| 408 | `SCRAPE_TIMEOUT`, `MAP_TIMEOUT` | Timed out |
| 409 | `BAD_REQUEST` | The crawl or batch has already ended |
| 413 | `validation_error` | Request body too large |
| 429 | `rate_limited` | Too many requests; see `Retry-After` |
| 500 | `SCRAPE_ALL_ENGINES_FAILED`, `SCRAPE_SSL_ERROR`, `UNKNOWN_ERROR` | The page could not be fetched, or something failed |
| 501 | `NOT_IMPLEMENTED` | Endpoint not supported |
| 503 | `browser_unavailable`, `queue_unavailable` | No browser, or Redis is not reachable |

As in Firecrawl, a host name that does not exist gives status 200 with `success: false` and the code `SCRAPE_DNS_RESOLUTION_ERROR`.

## Safe retries

The SDK's idempotency key (`x-idempotency-key`) works on `POST /v2/crawl` and `POST /v2/batch/scrape`, with the same rules as [Pawgrab's own](api.md#idempotency).

## Behind an HTTPS proxy

Job responses contain links to the next page of results, and the SDKs refuse a link whose address differs from the API URL. The proxy must therefore send `Host` and `X-Forwarded-Proto`, as in the [nginx example](deployment.md#reverse-proxy-nginx). If the proxy does not run on the same machine, also set `FORWARDED_ALLOW_IPS` to its address for the API process.

The watchers' WebSocket also needs the `Upgrade` and `Connection` headers from the `/v2/` block of that example.
