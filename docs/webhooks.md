# Webhooks

Crawls, batches, agent jobs and schedules take a `webhook_url`. Pawgrab sends a POST with JSON to it when the job ends. [Monitors](monitors.md#webhook-events) send their own events, signed in the same way.

## Payload

```json
{"job_id": "a1b2c3d4e5f6", "job_type": "crawl", "status": "completed", "pages_scraped": 5, "total_pages": null, "error": null}
```

`job_type` is `crawl`, `batch`, `batch_extract` or `agent`. `status` is `completed`, `failed` or `cancelled`. `pages_scraped` counts pages, or the pages an agent read. `total_pages` is set for batches only. The results are not in it: read them with the `GET` endpoint of the job.

## Progress events

`/crawl` and `/batch/scrape` also take `webhook_events`, a list of the events to send:

```bash
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://example.com",
    "webhook_url": "https://example.org/hook",
    "webhook_events": ["started", "page", "completed", "failed"]
  }'
```

| Event | Sent |
|---|---|
| `started` | When a worker starts the job |
| `page` | For each page, also failed ones |
| `completed`, `failed`, `cancelled` | When the job ends |

The payload then also has `event` and `data`. For `page`, `data` is the page as in the results of the job:

```json
{
  "job_id": "a1b2c3d4e5f6",
  "job_type": "crawl",
  "status": "in_progress",
  "pages_scraped": 3,
  "total_pages": null,
  "error": null,
  "event": "page",
  "data": {"success": true, "url": "https://example.com/about", "markdown": "# About\n\n..."}
}
```

- Only the events in the list are sent. Without `webhook_events` you get the final one, without `event` and `data`.
- A page larger than 1 MB is cut to `success`, `url`, `error` and `metadata`, with `content_omitted: true`.
- Pages that `robots.txt` blocks in a crawl send no event. They are in the [error list](crawling.md#failed-pages) of the job.
- `started` and `page` get only the quick retries below. After 3 of them failed in a row, the job stops sending progress. A slow receiver can also miss some.

## Delivery

A receiver should answer with a 2xx status within `PAWGRAB_WEBHOOK_TIMEOUT` (15 seconds). The URL must be public, and redirects are not followed.

After a timeout, a connection error, `408`, `425`, `429` or a 5xx answer, Pawgrab tries again up to `PAWGRAB_WEBHOOK_RETRIES` times (3) with growing pauses. If that fails for the event that ends a job, the worker tries again after 5 minutes, 30 minutes and 2 hours. Any other answer ends the delivery.

The same delivery can arrive twice. `X-Webhook-Id` stays the same on every attempt, so ignore an ID you have already handled.

## Signatures

With `PAWGRAB_WEBHOOK_SECRET` set, every request is signed:

| Header | Value |
|---|---|
| `X-Webhook-Id` | ID of the delivery, also without a secret |
| `X-Pawgrab-Timestamp` | Unix time of this attempt |
| `X-Pawgrab-Signature` | `sha256=` and the HMAC-SHA256 of the timestamp, a dot and the raw body |

Jobs of an [API key](access.md) are signed with the key's own `webhook_secret`, returned when the key was created. Jobs of the admin key use `PAWGRAB_WEBHOOK_SECRET` itself. Changing that setting changes the secret of every key.

Check the signature on the raw body and refuse old timestamps:

```python
import hashlib, hmac, time


def is_genuine(headers, body: bytes, secret: str) -> bool:
    timestamp = headers.get("X-Pawgrab-Timestamp", "")
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > 300:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers.get("X-Pawgrab-Signature", ""))
```

Where Pawgrab is installed, `pawgrab.utils.webhook_signature.verify_webhook(body, timestamp, signature, secret)` does the same.

## Test a receiver

```bash
curl -X POST http://localhost:8000/webhooks/test \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.org/hook"}'
```

```json
{"at": 1790000000, "status_code": 200, "error": null, "duration_ms": 41.1, "delivered": true, "signed": true}
```

This sends one sample with `job_type: "test"`, without retries.

## Delivery log

The deliveries of the last 7 days can be listed, inspected and sent again:

```bash
curl "http://localhost:8000/webhooks/deliveries?status=failed"
curl http://localhost:8000/webhooks/deliveries/a1b2c3d4e5f60718
curl -X POST http://localhost:8000/webhooks/deliveries/a1b2c3d4e5f60718/redeliver
```

```json
{
  "id": "a1b2c3d4e5f60718",
  "target": "https://example.org",
  "status": "retrying",
  "attempts": [{"at": 1790000000, "status_code": 500, "error": null, "duration_ms": 12.3}],
  "created_at": 1790000000,
  "next_attempt_at": 1790000300,
  "payload": {"job_id": "a1b2c3d4e5f6", "job_type": "crawl", "status": "completed", "pages_scraped": 5, "total_pages": null, "error": null}
}
```

- Filters: `job_id`, `status` (`pending`, `delivered`, `retrying`, `failed`), `page` and `limit` (default 50, max 200).
- `target` shows only the scheme and host, because the rest of the URL may be secret.
- `attempts` holds the last 20 attempts. The log lists the newest 1000 deliveries.
- `redeliver` sends the same payload and ID now, with a fresh signature. It returns `409` while the delivery is being sent.
- Only the events that end a job are logged. `started`, `page`, tests and monitor events are not; monitors count what was not accepted in `undelivered_events`.
