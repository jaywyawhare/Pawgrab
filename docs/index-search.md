# Content index

Pawgrab saves every page it scrapes. The index answers searches over those pages, ranked by
relevance, without a live fetch.

## How it fills

Every successful `/scrape`, `/crawl` page and `/agent` fetch is saved. Pages whose content
hash has not changed are skipped. Pages fetched with cookies, a session, a browser profile, page
actions or headers other than plain ones such as `Accept-Language` are never saved.

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/index/search` | Search cached pages, ranked by keyword relevance (BM25) |
| `GET`  | `/index/stats` | Index size and backing store |
| `DELETE` | `/index/{domain}` | Evict every cached page for a domain |

```bash
curl -X POST http://localhost:8000/index/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "authentication api key", "k": 5, "include_content": false}'
```

## Prefer the index from search

With `prefer_index: true`, `/search` returns results already in the index from there instead of
fetching them again. This applies to markdown-only requests; other formats are always fetched.

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `PAWGRAB_INDEX_ENABLED` | `true` | Master switch |
| `PAWGRAB_INDEX_TTL` | `604800` | Entry TTL in seconds (0 = no expiry) |
| `PAWGRAB_INDEX_MAX_ENTRIES` | `10000` | Cap on cached entries |

The index is stored in Redis, or in the memory of the process when Redis is unavailable.
