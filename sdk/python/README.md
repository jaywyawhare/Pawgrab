# Pawgrab Python SDK

Python client for the [Pawgrab](https://github.com/jaywyawhare/Pawgrab) web scraping API.

## Installation

```bash
git clone https://github.com/jaywyawhare/Pawgrab.git
pip install ./Pawgrab/sdk/python
```

## Quick Start

```python
from pawgrab_sdk import AgentOptions, CrawlOptions, PawgrabClient, ScrapeOptions

# Async usage
async with PawgrabClient("http://localhost:8000", api_key="your-key") as client:
    result = await client.scrape("https://example.com")
    print(result.markdown)

    # With options
    result = await client.scrape(
        "https://example.com",
        ScrapeOptions(
            formats=["markdown", "text"],
            llm_ready=True,
            cache_ttl=300,
        ),
    )

    # Extract structured data (needs an LLM provider on the server)
    answer = await client.agent(
        "Extract all product names and prices",
        AgentOptions(urls=["https://example.com"], effort="low"),
    )
    print(answer.data, answer.sources)

    # Crawl a site
    job = await client.crawl("https://example.com", CrawlOptions(max_pages=50))
    status = await client.wait_for_crawl(job.job_id)

# Sync usage
client = PawgrabClient("http://localhost:8000")
result = client.scrape_sync("https://example.com")
```
