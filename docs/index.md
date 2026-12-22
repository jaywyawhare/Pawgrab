---
hide:
  - navigation
  - toc
---

<div class="hero" markdown>

# Pawgrab

### Web scraping API. Returns clean Markdown, HTML, text, or structured JSON from any URL.

[Get Started](#install){ .md-button .md-button--primary }
[API Reference](api.md){ .md-button }

</div>

---

## Features

<div class="grid cards" markdown>

-   **Multiple Output Formats**

    ---

    Get results as Markdown, HTML, plain text, JSON, CSV, or XML

-   **Async Crawling**

    ---

    BFS/DFS/BestFirst strategies with depth and page limits via Redis job queue

-   **AI Extraction**

    ---

    Structured data via a language model, CSS selectors, XPath, or regex

-   **Smart JS Detection**

    ---

    curl_cffi first, automatic Patchright fallback for JS-heavy pages

-   **Anti-Bot Evasion**

    ---

    TLS fingerprint impersonation and stealth browser profiles

-   **Operations**

    ---

    Unified error responses, API rate limiting, request ID correlation, response timing, SSE heartbeats, idempotency keys, proxy rotation, robots.txt compliance, Docker Compose deployment

</div>

---

## Install

```bash
pip install pawgrab
patchright install chromium
```

## Quickstart

=== "CLI"

    ```bash
    # Start Redis (needed for /crawl)
    docker run -d -p 127.0.0.1:6379:6379 redis:7-alpine

    # Create a .env file
    pawgrab init

    # Run
    pawgrab serve
    ```

=== "Docker"

    ```bash
    cp .env.example .env   # then set PAWGRAB_API_KEY
    docker compose up
    ```

=== "curl"

    ```bash
    curl -X POST http://localhost:8000/scrape \
      -H 'Content-Type: application/json' \
      -d '{"url": "https://example.com"}'
    ```

---

## API Overview

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/scrape` | POST | Scrape a single URL |
| `/crawl` | POST | Async site crawl (returns job ID) |
| `/crawl/{job_id}` | GET | Poll crawl status with pagination |
| `/crawl/{job_id}/stream` | GET | Real-time SSE stream with heartbeats |
| `/agent` | POST | Structured data extraction from a goal |
| `/batch/extract` | POST | Structured data extraction from many URLs |
| `/batch/scrape` | POST | Batch scrape multiple URLs |
| `/batch/{job_id}` | GET | Poll batch status with pagination |
| `/search` | POST | Search the web and scrape results (parallel) |
| `/map` | POST | Discover URLs from sitemap |
| `/proxy/pool` | POST/GET | Manage proxy pool |
| `/index/search` | POST | Search pages already scraped |
| `/v2/*` | | [Firecrawl-compatible routes](firecrawl-compat.md) |
| `/health` | GET | Health check (API, Redis, browser pool, memory) |
| `/status` | GET | Service info and version |

[Full API Reference](api.md){ .md-button }

---

## License

[DBaJ-GPL v69.420](https://github.com/jaywyawhare/Pawgrab/blob/master/LICENSE)
