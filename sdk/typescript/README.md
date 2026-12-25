# pawgrab-sdk (TypeScript)

TypeScript client for the Pawgrab web scraping API, without dependencies.

## Install

```bash
git clone https://github.com/jaywyawhare/Pawgrab.git
(cd Pawgrab/sdk/typescript && npm install && npm run build)
npm install ./Pawgrab/sdk/typescript
```

## Usage

```typescript
import { PawgrabClient } from "pawgrab-sdk";

const client = new PawgrabClient("http://localhost:8000", process.env.PAWGRAB_API_KEY);

// Scrape (Markdown by default)
const page = await client.scrape("https://example.com");
console.log(page.markdown);

// Summary, answer and highlights from one fetch and one LLM call
const enriched = await client.scrape("https://example.com/article", {
  summary: true,
  question: "What is the main takeaway?",
  highlights: true,
});
console.log(enriched.summary, enriched.answer, enriched.highlights);

// Parse raw HTML without fetching
const parsed = await client.parse("<html><body><h1>Hello</h1></body></html>");

// Search with domain scoping
const serp = await client.search("python web scraping", {
  num_results: 5,
  exclude_domains: ["pinterest.com"],
});

// Structured extraction (requires an LLM provider on the server)
const { data } = await client.agent("Extract the main heading", {
  urls: ["https://example.com"],
});

// Crawl with polling
const job = await client.crawlAndWait("https://example.com", { max_pages: 10 });
console.log(job.results?.length);
```

### Page outputs

```typescript
const shop = await client.scrape("https://example.com", {
  links: true,
  images: true,
  page_metadata: true,
  parse_rules: { title: "h1", items: { selector: ".item", multiple: true, rules: { url: "a@href" } } },
});
console.log(shop.links, shop.parsed);
```

`parse` takes the same options for HTML you already have, except `raw_html`, `raw_base64` and `image_dimensions`.

### Browser capture

```typescript
const capture = await client.scrape("https://example.com", {
  mobile: true,
  color_scheme: "dark",
  wait_for_selector: "#results",
  block_popups: true,
  block_ads: true,
  screenshot: true,
  screenshot_options: { selector: "#results", format: "webp", quality: 80 },
  network_urls: ["*/api/*"],
});
for (const { url, body } of capture.network_responses ?? []) console.log(url, body);
```

These options need a browser on the server.

### Crawls, batches and maps

```typescript
const crawl = await client.crawl(
  "https://example.com",
  {
    max_pages: 200,
    include_path_patterns: ["^/docs/"],
    sitemap: "include",
    max_duration: 600,
    scrape_options: { links: true, page_metadata: true },
    webhook_url: "https://example.com/hooks/pawgrab",
    webhook_events: ["page", "completed", "failed"],
  },
  "docs-2026-01-31", // idempotency key
);
for await (const result of client.downloadCrawl(crawl.job_id)) console.log(result.url); // the results stored so far
const { errors } = await client.crawlErrors(crawl.job_id);

const batch = await client.batchScrape(["https://example.com/a", "not a url"], { ignore_invalid_urls: true });
console.log(batch.invalid_urls);

const map = await client.map("https://example.com", { search: "pricing", include_metadata: true });
```

`scrape_options` takes every scrape option; its `formats` override those of the job. With `prompt` an LLM chooses the
settings, `previewCrawl` shows them first, and `resume_job_id` continues a crawl that stopped early.

### Documents

```typescript
import { readFile } from "node:fs/promises";

const report = await client.parseFile(await readFile("report.pdf"), "report.pdf", { pages: "1-10", ocr: "auto" });
console.log(report.document.page_count, report.markdown);
const supported = await client.parseFormats();
```

`scrape` converts URLs that return a file; its `document` option takes the same `pages`, `ocr` and `include_pages`.

### Agent jobs

```typescript
const agentJob = await client.startAgentJob("Compare the prices of the two plans", {
  urls: ["https://example.com/pricing"],
  only_urls: true,
  max_seconds: 300,
});
for await (const event of client.agentJobEvents(agentJob.job_id)) console.log(event.event, event.data);
const { result } = await client.waitForAgentJob(agentJob.job_id);
console.log(result?.data, result?.field_sources);
```

`agentJobEvents` reconnects when the stream closes before the job ends; pass the id of the last step seen to continue from it.

### Browser sessions and profiles

```typescript
await client.saveProfile("shop", { cookies: [{ name: "sid", value: "...", domain: "shop.example.com" }] });
const orders = await client.scrape("https://shop.example.com/orders", { profile: "shop" });

const session = await client.createBrowserSession({ url: "https://shop.example.com", profile: "shop", save_profile: true });
await client.interactBrowserSession(session.id, { actions: [{ type: "click", selector: "#orders" }] });
await client.interactBrowserSession(session.id, { mode: "ai", prompt: "Open the latest order" }); // needs an LLM
const png = await client.screenshotBrowserSession(session.id);
await client.deleteBrowserSession(session.id); // saves the profile
```

A profile's cookies and storage are never returned.

### Search, answers and papers

```typescript
const news = await client.search("fusion energy", { vertical: "news", sort: "date", scrape: false, highlights: true });

// Needs an LLM provider on the server
const reply = await client.answer("How long is a drone registration valid in the US?", { depth: "deep" });
for (const { number, url, passage } of reply.citations) console.log(number, url, passage);

const paper = await client.paper("arxiv:1706.03762", { query: "how many attention heads" });
const related = await client.relatedPapers("arxiv:1706.03762", { mode: "citations" });
```

Requests wait two minutes, or 30 seconds longer than the server may take when `timeout`, `max_seconds` or `depth: "deep"`
asks for more.

### Brands, products and sites

```typescript
const brand = await client.brand({ domain: "example.com" }); // or { url }, or { email }
const styles = await client.styleguide({ domain: "example.com" });
const logo = await client.logo("example.com", { background: "dark" });
console.log(logo.content_type, logo.data.length);

const { product } = await client.product("https://shop.example.com/products/cap");
console.log(product?.price, product?.currency);

const { parsers } = await client.listSites();
const pkg = await client.extractSite("https://pypi.org/project/httpx/");
```

### Monitors

```typescript
const monitor = await client.createMonitor(
  "Pricing",
  { type: "page", url: "https://example.com/pricing", include_selectors: [".plans"] },
  { schedule: { cron: "0 9 * * *", timezone: "Europe/Berlin" }, webhook_url: "https://example.com/hooks/pawgrab" },
);
const started = await client.runMonitor(monitor.monitor_id);
const run = await client.waitForMonitorRun(monitor.monitor_id, started.run_id);
if (run.change_id) {
  const { changes } = await client.listMonitorChanges(monitor.monitor_id);
  console.log(changes[0].summary);
}
await client.updateMonitor(monitor.monitor_id, { status: "paused" });
```

The other targets are `sitemap`, `extract` (needs an LLM provider on the server) and `search`. The first run stores the
baseline and never counts as a change.

### Keys, activity and webhooks

```typescript
const admin = new PawgrabClient("http://localhost:8000", "admin-key", { tags: ["ops"] });
const key = await admin.createKey("ci", { scopes: ["scrape", "crawl"], allowed_domains: ["example.com"], expires_in_days: 30 });
console.log(key.key, key.webhook_secret); // shown only once

const refused = await admin.listActivity({ key_id: key.id, errors_only: true });
console.log((await admin.queueStatus()).worker_running);

const { deliveries } = await admin.listWebhookDeliveries({ status: "failed" });
for (const { id } of deliveries) await admin.redeliverWebhook(id);
```

Keys need the server's admin key. `tags` label the client's requests in the activity log. Crawl and batch progress events
(`started`, `page`) are not in the delivery log, and neither are monitor webhooks.

### Pages as text

```typescript
const text = await client.read("https://example.com", { format: "text", selector: "main" });
const results = await client.searchText("web scraping", { num: 3, read: true });
```

### Errors

A failed request throws `PawgrabError` with `status`, `message` and `code`.

API key is read from `PAWGRAB_API_KEY` when not passed to the constructor.
