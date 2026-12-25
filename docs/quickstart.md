# Quick Start

## Installation

```bash
pip install pawgrab
patchright install chromium
```

## Option 1: CLI

```bash
# Scrape a URL
pawgrab scrape https://example.com

# Scrape with JavaScript rendering
pawgrab scrape https://example.com --js

# Extract structured data with a language model (needs PAWGRAB_OPENAI_API_KEY)
pawgrab agent "Extract the main heading" --url https://example.com

# Start the API server
pawgrab serve
```

## Option 2: Docker Compose

```bash
git clone https://github.com/jaywyawhare/Pawgrab.git
cd Pawgrab
cp .env.example .env
# Edit .env and set PAWGRAB_API_KEY; the API does not start without it

docker compose up
```

This starts three services:
- **API server** on port 8000
- **ARQ worker** for crawls, batches, agent jobs and monitors
- **Redis** for the job queue, cache and idempotency

## Option 3: Manual Setup

```bash
# Install
pip install pawgrab
patchright install chromium

# Start Redis (needed for /crawl and /batch)
docker run -d -p 127.0.0.1:6379:6379 redis:7-alpine

# Create a .env file, then set PAWGRAB_API_KEY in it
pawgrab init

# Start the server
pawgrab serve

# In a second terminal, start the worker for crawls and batches
arq pawgrab.queue.worker.WorkerSettings
```

## Your First Scrape

With the server running, send a request. If you set `PAWGRAB_API_KEY`, add `-H "Authorization: Bearer <key>"` to every request.

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://news.ycombinator.com",
    "formats": ["markdown", "text"]
  }'
```

Or with Python:

```python
import requests

response = requests.post("http://localhost:8000/scrape", json={"url": "https://news.ycombinator.com", "formats": ["markdown", "text"], "wait_for_js": True})

data = response.json()
print(data["markdown"])
```

## Your First Crawl

Crawl a site in the background:

```bash
# Start a crawl job
curl -X POST http://localhost:8000/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://docs.example.com",
    "max_pages": 20,
    "max_depth": 3,
    "formats": ["markdown"]
  }'

# Response: {"job_id": "a1b2c3d4e5f6", "status": "queued", ...}

# Poll for results
curl http://localhost:8000/crawl/a1b2c3d4e5f6
```

## Your First Extraction

This needs a language model, for example `PAWGRAB_OPENAI_API_KEY` in your `.env` file:

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "Extract all products with name, price, and description",
    "urls": ["https://example.com/products"]
  }'
```

## Next Steps

- [Scraping Guide](scraping.md): Formats, filters, captures and page actions
- [Crawling Guide](crawling.md): Strategies, polling, webhooks and recovery
- [Documents](documents.md): PDF, Office and other files, by URL or upload
- [Extraction Guide](extraction.md): Structured data with or without a language model
- [Search and answers](search.md): Search verticals, cited answers and papers
- [Product and site data](site-data.md): Shops and known sites as fields
- [Monitors](monitors.md): Scheduled change checks
- [Browser sessions](browser-sessions.md): Pages that stay open, and saved logins
- [API keys and activity](access.md): A key with its own limits for each client
- [API Reference](api.md): Every endpoint
- [Configuration](configuration.md): Every environment variable
