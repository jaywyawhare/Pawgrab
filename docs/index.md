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

    BFS/DFS/BestFirst strategies with [page, depth, path and duplicate rules](crawling.md) via Redis job queue

-   **Documents**

    ---

    [PDF, Office, EPUB, email and images](documents.md) by URL or upload, with OCR for scans

-   **Browser Sessions**

    ---

    [Pages that stay open](browser-sessions.md) between requests, and profiles that keep a login

-   **AI Extraction**

    ---

    Structured data via a language model, CSS selectors, XPath, or regex

-   **Page Data Without a Model**

    ---

    Links, images, contacts, metadata and your own fields by CSS selector, products from shops that publish structured data, and 20 [known sites](site-data.md)

-   **Search and Answers**

    ---

    Web, news, papers, developer sources and government sites, and [answers with checked citations](search.md)

-   **Brand and Style Guide**

    ---

    [Logos, colors, fonts and contact details](brand.md) of a company from its website

-   **Monitors**

    ---

    [Scheduled checks](monitors.md) of pages, sitemaps, extracted fields and searches, with signed webhooks

-   **JavaScript Detection**

    ---

    Plain HTTP first, a browser only for pages that need JavaScript

-   **Anti-Bot Evasion**

    ---

    TLS fingerprint impersonation and stealth browser profiles

-   **API Keys and Activity**

    ---

    [A key per client](access.md) with scopes, limits and allowed domains, and a log of its requests

-   **Operations**

    ---

    Unified error responses, API rate limiting, request ID correlation, response timing, SSE heartbeats, idempotency keys, [signed webhooks](webhooks.md), proxy rotation, robots.txt compliance, Docker Compose deployment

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
| `/r/{url}` | GET | Read a page with a plain GET |
| `/parse/file` | POST | Convert an uploaded document |
| `/crawl` | POST | Async site crawl (returns job ID) |
| `/crawl/{job_id}` | GET | Poll crawl status with pagination |
| `/crawl/{job_id}/stream` | GET | SSE stream of the results |
| `/agent` | POST | Structured data extraction from a goal |
| `/agent/jobs` | POST/GET | Run the agent in the background, with a trace |
| `/batch/extract` | POST | Structured data extraction from many URLs |
| `/batch/scrape` | POST | Batch scrape multiple URLs |
| `/batch/{job_id}` | GET | Poll batch status with pagination |
| `/search` | POST | Search the web, news, papers, developer sources or government sites and scrape results (parallel) |
| `/s/{query}` | GET | Search with a plain GET |
| `/answer` | POST | Answer a question with checked citations |
| `/papers` | GET | Look up a research paper or search inside it |
| `/product` | POST | Product fields of a shop page |
| `/extract/site` | POST | Structured fields of a known public page |
| `/brand` | POST | Logos, colors, fonts and contacts of a brand |
| `/styleguide` | POST | Typography, colors and components of a page |
| `/logo/{domain}` | GET | Best logo of a site as an image |
| `/monitors` | POST/GET | Watch pages, sitemaps, fields and searches |
| `/browser/sessions` | POST/GET | Keep a browser page open and drive it |
| `/browser/profiles` | GET | Saved cookies and local storage |
| `/map` | POST | Discover URLs from sitemap |
| `/proxy/pool` | POST/GET | Manage proxy pool |
| `/index/search` | POST | Search pages already scraped |
| `/keys` | POST/GET | API keys with scopes and limits |
| `/activity` | GET | Latest requests |
| `/queue/status` | GET | Waiting and running jobs |
| `/webhooks/deliveries` | GET | Webhook delivery log |
| `/health` | GET | Health check (API, Redis, browser pool, memory) |
| `/status` | GET | Service info and version |

[Full API Reference](api.md){ .md-button }

---

## License

[DBaJ-GPL v69.420](https://github.com/jaywyawhare/Pawgrab/blob/master/LICENSE)
