# Monitors

A monitor checks a page, a sitemap, extracted fields or a web search on a schedule and records what changed. Monitors need Redis and a running worker (`arq pawgrab.queue.worker.WorkerSettings`).

For a one-off comparison without a schedule, use the `monitor` option of [`/scrape`](scraping.md#change-tracking).

## Create a monitor

```bash
curl -X POST http://localhost:8000/monitors \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "Pricing",
    "target": {
      "type": "page",
      "url": "https://example.com/pricing",
      "include_selectors": ["#price"],
      "ignore_patterns": ["Updated .*"]
    },
    "schedule": {"cron": "0 9 * * 1-5", "timezone": "Asia/Kolkata"},
    "webhook_url": "https://example.com/hook"
  }'
```

Returns `201` with the monitor and queues its first run. That run stores a snapshot and never counts as a change. Later runs compare with the snapshot.

| Field | Default | Description |
|---|---|---|
| `name` | required | Up to 200 characters |
| `target` | required | What to watch, see below |
| `schedule` | once a day | Either `interval_minutes` (1 to 525600) or `cron`, with an optional `timezone` for the cron expression (default `UTC`) |
| `goal` | none | The changes that matter, in plain language, up to 2000 characters. Needs a language model |
| `webhook_url` | none | Gets the changed, failed and recovered events |

`cron` has five fields (minute, hour, day, month, weekday) or is an alias such as `@daily`. Unknown fields anywhere in the request are refused with `422`. Send an [`Idempotency-Key`](api.md#idempotency) to retry safely.

## Targets

### Page

Compares the text of a page line by line.

| Field | Default | Description |
|---|---|---|
| `url` | required | The page |
| `include_selectors` | `[]` | CSS selectors of the regions to watch, at most 50. Empty means the main content |
| `exclude_selectors` | `[]` | CSS selectors removed before comparing, at most 50 |
| `only_main_content` | `true` | `false` watches the whole page when `include_selectors` is empty |
| `ignore_patterns` | `[]` | Regular expressions whose matches never count as a change, at most 20 |
| `wait_for_js` | `null` | `true` renders the page in a browser, `false` never does, `null` decides per page |

A page that was rendered for its snapshot is rendered on every later run.

### Sitemap

Reports URLs that were added to or removed from a site's sitemaps.

```json
{"type": "sitemap", "url": "https://example.com", "include_path_patterns": ["^/blog/"]}
```

`url` is a sitemap file (`.xml` or `.xml.gz`) or any page of the site. `include_path_patterns` and `exclude_path_patterns` are regular expressions matched against the URL path, at most 50 each. A monitor watches up to 10,000 URLs of the target's own site, and fails with a message when more match. URLs over 2048 characters are ignored.

### Extract

Extracts fields with a language model and compares them one by one. The model is not called while the text of the page is unchanged.

```json
{
  "type": "extract",
  "url": "https://example.com/product",
  "json_schema": {
    "type": "object",
    "properties": {"price": {"type": "number"}, "in_stock": {"type": "boolean"}}
  }
}
```

Optional: `prompt` (up to 2000 characters), `ignore_patterns`, `wait_for_js`. The schema must describe an object with `properties` and be at most 20,000 characters. `$ref` may only point inside the schema (`#...`), and `patternProperties` is not supported. Of a very long page only the first `PAWGRAB_LLM_MAX_CHUNKS` parts are read.

### Search

Reports results that were not seen before for a web search.

```json
{"type": "search", "query": "web scraping api", "num_results": 10, "exclude_domains": ["example.com"]}
```

Optional: `num_results` (default 10, max 20), `time_range` (`day`, `week`, `month`, `year`), `region` (default `us-en`), `include_domains`, `exclude_domains`. Domains are names such as `example.com`, not URLs, at most 50 per list. It uses the engines set in [Search](configuration.md#search). Engines answer the same query differently from one time to the next, so an older result can still be reported as new now and then.

## What counts as a change

- Every difference is read again 3 seconds later. Only what both reads agree on is reported.
- White space, `49` against `49.0` and the order of a list do not count.
- A failed check is recorded as a failed run and never creates a change. This covers HTTP errors, bot protection, redirects to a login page, empty pages, selectors that match nothing, sitemaps that cannot be read and extractions that do not fit the schema.
- With a `goal`, the language model judges each difference. A difference that does not matter creates no change; the verdict is in the run's `judgment`, and the new state becomes the snapshot. Without a language model such a run fails with `llm_unavailable`.

## Manage monitors

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/monitors` | List, newest first. Filters: `status` (`active`, `paused`), `target_type` |
| `GET` | `/monitors/{monitor_id}` | One monitor. `include_snapshot=true` adds the stored `snapshot` |
| `PATCH` | `/monitors/{monitor_id}` | Change `name`, `target`, `schedule`, `goal`, `webhook_url` or `status` |
| `DELETE` | `/monitors/{monitor_id}` | Delete it with its snapshot, runs and changes |
| `POST` | `/monitors/{monitor_id}/run` | Run now, paused or not, without moving the schedule |
| `GET` | `/monitors/{monitor_id}/runs` | Runs, newest first |
| `GET` | `/monitors/{monitor_id}/runs/{run_id}` | One run |
| `GET` | `/monitors/{monitor_id}/changes` | Changes with their details, newest first |

Lists take `page` and `limit` (default 25, max 100) and return `total` and `has_next`.

```bash
# Pause, and resume with a run right away
curl -X PATCH http://localhost:8000/monitors/a1b2c3d4e5f6 \
  -H 'Content-Type: application/json' -d '{"status": "paused"}'
curl -X PATCH http://localhost:8000/monitors/a1b2c3d4e5f6 \
  -H 'Content-Type: application/json' -d '{"status": "active"}'

# Run now
curl -X POST http://localhost:8000/monitors/a1b2c3d4e5f6/run
```

`null` removes `goal` or `webhook_url`. A new `target` replaces the whole old one, starts a new snapshot and resets the failure count. `POST .../run` returns `202` with the run, or the unfinished run when there is one.

A monitor has `next_run_at` (`null` while paused), `active_run_id` (a run that is queued or in progress) and `baseline_at` (when the snapshot was stored). Its health is in `last_run_at`, `last_change_at`, `consecutive_failures`, `last_error` (`code` and `message`) and `undelivered_events`. Times are Unix seconds.

### Runs

`status` is `queued`, `running`, `completed`, `failed` or `skipped`. A run has `trigger` (`schedule` or `manual`), `baseline` (it stored the first snapshot), `change_id`, `judgment`, `error`, `started_at` and `finished_at`.

### Changes

```json
{
  "change_id": "0f1e2d3c4b5a",
  "monitor_id": "a1b2c3d4e5f6",
  "run_id": "9a8b7c6d5e4f",
  "detected_at": 1790000000,
  "target_type": "extract",
  "summary": "1 fields of https://example.com/product changed",
  "added_count": 0,
  "removed_count": 0,
  "modified_count": 1,
  "diff": null,
  "fields": [{"path": "$.price", "change": "modified", "old": 24, "new": 31}],
  "added_urls": [],
  "removed_urls": [],
  "new_results": [],
  "truncated": false,
  "judgment": null
}
```

The details are in the field for the target: `diff` (page, a unified line diff), `fields` (extract), `added_urls` and `removed_urls` (sitemap) or `new_results` (search, with `url`, `title` and `snippet`). `truncated` means the details were cut; the counts stay exact.

## Webhook events

| Event | Sent when |
|---|---|
| `monitor.changed` | A change was found. `change` holds it |
| `monitor.failed` | The first failed run in a row. `error` holds the reason |
| `monitor.recovered` | The first successful run after a failure |

```json
{
  "event_id": "5f0c1d2e3b4a59687f6e5d4c3b2a1908",
  "event": "monitor.failed",
  "monitor_id": "a1b2c3d4e5f6",
  "monitor_name": "Pricing",
  "target": {"type": "page", "url": "https://example.com/pricing"},
  "run_id": "9a8b7c6d5e4f",
  "created_at": 1790000000,
  "change": null,
  "error": {"code": "fetch_failed", "message": "The page returned HTTP 503"}
}
```

`target` holds every field of the target; the example is shortened. Events are [signed](webhooks.md#signatures) when `PAWGRAB_WEBHOOK_SECRET` is set. They are not in the [delivery log](webhooks.md#delivery-log). An event that is not accepted is tried again for about two and a half hours, then counted in `undelivered_events`. The same event can arrive twice, so ignore an `event_id` you have already handled.

## Limits

- `PAWGRAB_MONITORS_MAX` monitors at once (default 500). One more is refused with `409`.
- A monitor belongs to the [API key](access.md) that created it and runs within its domain limits. After the key is revoked or has expired, each run fails with `invalid_api_key`.
- Each monitor keeps its latest 100 runs and 50 changes. Everything is in Redis and stays until the monitor is deleted.
- A page is compared up to 10,000 lines. A change holds at most 400 diff lines, 200 fields and 200 added and 200 removed URLs.
- The worker looks for due monitors once a minute, and a run may use 60 percent of `PAWGRAB_WORKER_JOB_TIMEOUT` (360 seconds by default).
- A worker that dies during a run leaves it unfinished until its deadline has passed. It is then marked `failed`.
