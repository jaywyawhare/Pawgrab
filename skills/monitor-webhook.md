# Skill: Monitor a page and send a webhook on change

Scrape a page with change tracking on a timer, and call a webhook only when the
content really changed.

`/schedule` cannot do this on its own: it runs crawls, and its webhook reports that
a crawl finished, not what changed. Let your own scheduler (cron, n8n, CI) run the
steps below.

## Steps

1. Scrape with monitoring on. The first run stores the current version.
   ```bash
   curl -X POST $PAWGRAB/scrape \
     -H 'Content-Type: application/json' \
     -d '{"url": "https://example.com/status", "monitor": true, "monitor_ttl": 604800}'
   ```
   Use a `monitor_ttl` (seconds) longer than the time between runs, or there is nothing
   to compare with.

2. Read `diff` in the response. When its `change_type` is not `unchanged`, send it on.
   ```bash
   curl -s -X POST $PAWGRAB/scrape \
     -H 'Content-Type: application/json' \
     -d '{"url": "https://example.com/status", "monitor": true, "monitor_ttl": 604800}' \
     | jq -e -c 'select(.diff != null and .diff.change_type != "unchanged") | .diff' \
     | xargs -r -d '\n' -n1 curl -X POST https://hooks.example.com/pawgrab \
         -H 'Content-Type: application/json' -d
   ```
