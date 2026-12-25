# API keys and activity

`PAWGRAB_API_KEY` is the admin key of a server. With it you can create more keys, each with its own endpoints, domains and limits. Keys need Redis.

Without `PAWGRAB_API_KEY` the server accepts every request, and creating keys is refused with `409`.

## Create a key

```bash
curl -X POST http://localhost:8000/keys \
  -H "Authorization: Bearer $PAWGRAB_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "price checker",
    "scopes": ["scrape", "crawl"],
    "allowed_domains": ["example.com"],
    "blocked_domains": ["admin.example.com"],
    "rate_limit_rpm": 60,
    "max_concurrency": 2,
    "expires_in_days": 90
  }'
```

```json
{
  "id": "0a1b2c3d4e5f",
  "name": "price checker",
  "scopes": ["crawl", "scrape"],
  "allowed_domains": ["example.com"],
  "blocked_domains": ["admin.example.com"],
  "rate_limit_rpm": 60,
  "max_concurrency": 2,
  "created_at": 1790000000,
  "expires_at": 1797776000,
  "expired": false,
  "key": "pgk_0a1b2c3d4e5f_...",
  "webhook_secret": null
}
```

`key` is shown only here. The server stores a digest of it, so a lost key cannot be recovered: revoke it and create another. The client sends it like the admin key, as `Authorization: Bearer pgk_...`.

| Field | Default | Description |
|---|---|---|
| `name` | required | Label of up to 100 characters |
| `scopes` | `[]` | Endpoint groups the key may use, see below. Empty means all of them |
| `allowed_domains` | `[]` | The key may only read these domains and their subdomains, at most 200. Empty means any |
| `blocked_domains` | `[]` | Domains it may never read, subdomains included. They win over `allowed_domains` |
| `rate_limit_rpm` | the server's | Requests per minute |
| `max_concurrency` | none | Requests in progress at once, and pages its jobs scrape at once in each worker |
| `expires_in_days` | never | Days until the key stops working, up to 3650 |

`webhook_secret` signs the [webhooks](webhooks.md#signatures) of this key. It is `null` when the server has no `PAWGRAB_WEBHOOK_SECRET`.

A key cannot be changed later. A server holds up to 1000 keys.

```bash
curl http://localhost:8000/keys -H "Authorization: Bearer $PAWGRAB_API_KEY"
curl -X DELETE http://localhost:8000/keys/0a1b2c3d4e5f -H "Authorization: Bearer $PAWGRAB_API_KEY"
```

`GET /keys` returns the keys without their tokens, and `available_scopes`. `DELETE` revokes a key at once: its running jobs are cancelled, its queued jobs and schedules no longer start, its browser profiles are deleted, and its monitors fail with `invalid_api_key`. When a key expires, its jobs, schedules and monitors stop working in the same way, but nothing is deleted.

## Scopes

| Scope | Endpoints |
|---|---|
| `scrape` | `POST /scrape`, `GET /r/{url}` |
| `search` | `POST /search`, `GET /s/{query}`, `/papers` |
| `answer` | `/answer` |
| `crawl` | `/crawl` and everything below it |
| `batch` | `/batch/scrape`, `/batch/extract` and their jobs |
| `map` | `/map` |
| `agent` | `/agent`, `/agent/jobs` |
| `extract` | `/extract/site`, `/extract/sites` |
| `product` | `/product` |
| `brand` | `/brand`, `/styleguide`, `/logo` |
| `parse` | `/parse`, `/parse/file`, `/parse/formats` |
| `reader` | `/read`, `/transcript`, `/feed`, `/reddit`, `/github` |
| `index` | `/index/search`, `/index/stats` |
| `interact` | `/scrape/live` and the live pages |
| `browser sessions` | `/browser/sessions` |
| `browser profiles` | `/browser/profiles` |
| `sessions` | `/session` |
| `schedule` | `/schedule`, `/schedules` |
| `monitors` | `/monitors` |
| `webhooks` | `/webhooks` |
| `activity` | `/activity`, `/queue/status` |

An endpoint outside the scopes answers `403` with `insufficient_scope`. Every key can use the health endpoints and `GET /usage/{client_key}`.

These always need the admin key: `/keys`, `/metrics`, `/metrics.json`, `/metrics/browser-pool`, `/dead-letters`, `/usage`, `/proxy/pool` and `DELETE /index/{domain}`.

## Domain limits

Write domains as `example.com`; subdomains are always included. A request for a domain outside the limits gets `403` with `domain_not_allowed`. The limits also cover redirects, pages reached by page actions, cached and indexed pages, search results, and the pages of crawls, batches, schedules and monitors. In a job only the refused pages fail.

They do not cover frames from other sites that a page embeds, or the address of a webhook. A redirect inside the browser can request a forbidden page once before it is refused, but its content is never returned.

## What a key can see

A key sees only its own crawls, batches, agent jobs, schedules, monitors, sessions, browser profiles, webhook deliveries and activity. Anything else answers `404`. The admin key sees those of every key, except browser profiles, which only their own key can use.

Rate and concurrency limits are counted in each process, so several API or worker processes multiply them. A request above `max_concurrency` gets `429` with `Retry-After: 1`. Reading endpoints (`GET`, apart from `/r/` and `/s/`) do not count.

## Activity log

`GET /activity` lists the last 2000 requests of the server, newest first:

```bash
curl "http://localhost:8000/activity?host=example.com&errors_only=true" \
  -H "Authorization: Bearer $PAWGRAB_API_KEY"
```

```json
{
  "requests": [
    {
      "request_id": "a1b2c3d4e5f6",
      "timestamp": 1790000000.123,
      "method": "POST",
      "endpoint": "/scrape",
      "status": 403,
      "duration_ms": 12.4,
      "key_id": "0a1b2c3d4e5f",
      "target_hosts": ["admin.example.com"],
      "cache_hit": false,
      "tags": ["nightly"]
    }
  ],
  "total": 1,
  "page": 1,
  "limit": 50,
  "has_next": false
}
```

Filters: `key_id` (`admin` for the admin key), `endpoint` (the route, such as `/crawl/{job_id}`), `host`, `status`, `errors_only`, `tag`, and `page` and `limit` (max 200).

To label a request, send the header `X-Pawgrab-Tags: nightly,team:a`. It takes up to 10 tags of 50 characters, made of letters, digits and `_ . : / -`; others are ignored.

The log has hosts, at most 10 per request, but no full URLs, bodies or credentials. Requests refused with `401`, by a rate or concurrency limit, or answered from an `Idempotency-Key` are not in it, nor are `/health` and the other public pages.

## Queue status

```bash
curl http://localhost:8000/queue/status -H "Authorization: Bearer $PAWGRAB_API_KEY"
```

```json
{
  "worker_running": true,
  "waiting": 0,
  "jobs": {"crawl": {"completed": 3}, "batch": {}, "batch_extract": {}, "agent": {"in_progress": 1}}
}
```

`worker_running` tells whether a worker reported in during the last three minutes. `jobs` counts the 500 newest jobs of each type by status. A managed key counts only its own jobs and gets `waiting: null`.
