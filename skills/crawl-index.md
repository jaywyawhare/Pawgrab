# Skill: Crawl → content index

Crawl a site once; every page is saved in the content index. Later queries are
answered from the index, ranked, without a live fetch.

## Steps

1. Start a crawl.
   ```bash
   curl -X POST $PAWGRAB/crawl \
     -H 'Content-Type: application/json' \
     -d '{"url": "https://docs.example.com", "max_pages": 100}'
   ```

2. Search the index.
   ```bash
   curl -X POST $PAWGRAB/index/search \
     -H 'Content-Type: application/json' \
     -d '{"query": "authentication api key", "k": 5}'
   ```

3. Or let `/search` prefer the index for already-seen URLs:
   ```bash
   curl -X POST $PAWGRAB/search \
     -H 'Content-Type: application/json' \
     -d '{"query": "example docs auth", "prefer_index": true}'
   ```
