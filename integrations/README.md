# Pawgrab integrations

| Platform | Folder | Status |
|----------|--------|--------|
| n8n | [`n8n/`](./n8n) | Community node, installed from source. Not published on npm |
| Zapier | [`zapier/`](./zapier) | Private app you push to your own Zapier account. Not in the app directory |
| Webhooks | `webhook_url` on `/crawl`, `/batch/scrape`, `/batch/extract`, `/schedule`, `/agent/jobs` and `/monitors` | Built in |

Both call a Pawgrab server that you run and send its API key as `Authorization: Bearer <key>`.
For anything they do not cover, use the platform's own HTTP request step with the [API reference](../docs/api.md).
