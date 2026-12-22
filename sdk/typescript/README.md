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

API key is read from `PAWGRAB_API_KEY` when not passed to the constructor.
