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

Scraping, parsing, searching, starting a crawl, the agent and everything below also exist without asyncio, under the same
name with `_sync` at the end, except the `wait_for_` methods. `scrape`, `parse`, `parse_file`, `agent` and `crawl` return
objects; most other methods return the API's JSON as a dict, typed in `pawgrab_sdk.types`.

## Page Outputs

```python
from pawgrab_sdk import ParseOptions

page = client.scrape_sync(
    "https://example.com",
    ScrapeOptions(
        links=True,
        images=True,
        page_metadata=True,
        parse_rules={"title": "h1", "items": {"selector": ".item", "multiple": True, "rules": {"url": "a@href"}}},
    ),
)
print(page.links, page.parsed)

# The same options for HTML you already have
page = client.parse_sync("<h1>Hello</h1>", ParseOptions(url="https://example.com", parse_rules={"title": "h1"}))
```

## Browser Capture

```python
import base64

page = client.scrape_sync(
    "https://example.com",
    ScrapeOptions(
        mobile=True,
        color_scheme="dark",
        wait_for_selector="#results",
        block_popups=True,
        block_ads=True,
        screenshot=True,
        screenshot_options={"selector": "#results", "format": "webp", "quality": 80},
        network_urls=["*/api/*"],
    ),
)
image = base64.b64decode(page.screenshot_base64)
for response in page.network_responses:
    print(response["url"], response["body"])
```

These options need a browser on the server.

## Crawls, Batches and Maps

```python
async with PawgrabClient("http://localhost:8000") as client:
    job = await client.crawl(
        "https://example.com",
        CrawlOptions(
            max_pages=200,
            include_path_patterns=["^/docs/"],
            sitemap="include",
            max_concurrency=4,
            max_duration=600,
            scrape_options=ScrapeOptions(links=True, page_metadata=True),
            webhook_url="https://example.com/hooks/pawgrab",
            webhook_events=["page", "completed", "failed"],
        ),
        idempotency_key="docs-2026-01-31",
    )
    await client.wait_for_crawl(job.job_id)
    async for page in client.download_crawl(job.job_id):
        print(page["url"])
    errors = await client.get_crawl_errors(job.job_id)

    batch = await client.batch_scrape(["https://example.com/a", "not a url"], ignore_invalid_urls=True)
    print(batch["invalid_urls"])

    site = await client.map("https://example.com", search="pricing", include_metadata=True)
```

`scrape_options` takes every scrape option; its `formats` override those of the job. `CrawlOptions(prompt="...")` lets an
LLM choose the settings, `preview_crawl` shows them first, and `resume_job_id` continues a crawl that stopped early.
Options you leave out are not sent, so the server's defaults or the generated settings apply.

## Documents

```python
report = client.parse_file_sync("report.pdf", pages="1-10", ocr="auto", include_pages=True)
print(report.document["page_count"], report.markdown)

table = client.parse_file_sync(b"a,b\n1,2\n", "table.csv", formats=["json"])
formats = client.parse_formats_sync()

# A URL that returns a file
page = client.scrape_sync("https://example.com/report.pdf", ScrapeOptions(document={"pages": "1-3"}))
```

## Agent Jobs

```python
async with PawgrabClient("http://localhost:8000") as client:
    job = await client.start_agent_job(
        "Compare the prices of the two plans",
        AgentOptions(urls=["https://example.com/pricing"], only_urls=True, max_seconds=300),
    )
    async for event in client.agent_job_events(job["job_id"]):
        print(event["event"], event["data"])
    done = await client.wait_for_agent_job(job["job_id"])
    print(done["result"]["data"], done["result"]["field_sources"])
```

`agent_job_events` reconnects when the stream closes before the job ends; pass `last_event_id` to continue from an earlier
step. `cancel_agent_job` stops a job.

## Browser Sessions and Profiles

```python
client.save_profile_sync("shop", cookies=[{"name": "sid", "value": "...", "domain": "shop.example.com"}])
page = client.scrape_sync("https://shop.example.com/orders", ScrapeOptions(profile="shop"))

session = client.create_browser_session_sync(url="https://shop.example.com", profile="shop", save_profile=True)
client.interact_browser_session_sync(session["id"], actions=[{"type": "click", "selector": "#orders"}])
client.interact_browser_session_sync(session["id"], mode="ai", prompt="Open the latest order")  # needs an LLM
png = client.screenshot_browser_session_sync(session["id"])
client.delete_browser_session_sync(session["id"])  # saves the profile
```

A profile's cookies and storage are never returned.

## Search, Answers and Papers

```python
from pawgrab_sdk import AnswerOptions, SearchOptions

news = client.search_sync("fusion energy", SearchOptions(vertical="news", sort="date", scrape=False, highlights=True))

# Needs an LLM provider on the server
reply = client.answer_sync("How long is a drone registration valid in the US?", AnswerOptions(depth="deep"))
for citation in reply["citations"]:
    print(citation["number"], citation["url"], citation["passage"])

paper = client.paper_sync("arxiv:1706.03762", query="how many attention heads")
related = client.related_papers_sync("arxiv:1706.03762", mode="citations")
```

The client waits at least 30 seconds longer than the `timeout` or `max_seconds` sent to the server, or than the 150 seconds of a deep
answer, even when its own timeout is shorter.

## Brands, Products and Sites

```python
brand = client.brand_sync("example.com")  # or url="...", or email="..."
styles = client.styleguide_sync("example.com")
logo = client.logo_sync("example.com", background="dark")
print(logo.content_type, len(logo.data))

shop = client.product_sync("https://shop.example.com/products/cap")
if shop["product"]:
    print(shop["product"]["price"], shop["product"]["currency"])

package = client.extract_site_sync("https://pypi.org/project/httpx/")
print([parser["name"] for parser in client.list_sites_sync()["parsers"]])
```

## Monitors

```python
async with PawgrabClient("http://localhost:8000") as client:
    monitor = await client.create_monitor(
        "Pricing",
        {"type": "page", "url": "https://example.com/pricing", "include_selectors": [".plans"]},
        schedule={"cron": "0 9 * * *", "timezone": "Europe/Berlin"},
        webhook_url="https://example.com/hooks/pawgrab",
    )
    run = await client.run_monitor(monitor["monitor_id"])
    run = await client.wait_for_monitor_run(monitor["monitor_id"], run["run_id"])
    if run["change_id"]:
        changes = await client.list_monitor_changes(monitor["monitor_id"])
        print(changes["changes"][0]["summary"])
    await client.update_monitor(monitor["monitor_id"], status="paused")
```

The other targets are `sitemap`, `extract` (needs an LLM provider on the server) and `search`. The first run stores the
baseline and never counts as a change.

## Keys, Activity and Webhooks

```python
admin = PawgrabClient("http://localhost:8000", api_key="admin-key", tags=["ops"])
key = admin.create_key_sync("ci", scopes=["scrape", "crawl"], allowed_domains=["example.com"], expires_in_days=30)
print(key["key"], key["webhook_secret"])  # shown only once

refused = admin.list_activity_sync(key_id=key["id"], errors_only=True)
print(admin.queue_status_sync()["worker_running"])

for delivery in admin.list_webhook_deliveries_sync(status="failed")["deliveries"]:
    admin.redeliver_webhook_sync(delivery["id"])
```

Keys need the server's admin key. `tags` label the client's requests in the activity log. Crawl and batch progress events
(`started`, `page`) are not in the delivery log, and neither are monitor webhooks.

## Pages as Text

```python
text = client.read_sync("https://example.com", format="text", selector="main")
results = client.search_text_sync("web scraping", num=3, read=True)
```

## Errors

A failed request raises `PawgrabError` with `status_code`, `message`, `code` and `details`.
