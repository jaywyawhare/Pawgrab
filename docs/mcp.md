# MCP Server

The [Model Context Protocol](https://modelcontextprotocol.io) server lets AI clients use
Pawgrab as tools. It forwards each tool call to a running Pawgrab API, so start the API first.

## Install

```bash
pip install "pawgrab[mcp]"
```

## Run

```bash
# 1. Start the API (in one shell)
pawgrab serve

# 2. Run the MCP server over stdio (in another)
pawgrab mcp
```

By default the server talks to `http://localhost:8000`. Override it with the
`--api-url` flag or the `PAWGRAB_MCP_API_URL` environment variable:

```bash
pawgrab mcp --api-url https://pawgrab.internal
```

If the API requires authentication (`PAWGRAB_API_KEY` is set), the MCP server
needs a key in its own environment and sends it as a `Bearer` token. Use a [managed key](access.md)
to limit what an AI client may do.

## Client configuration

Register Pawgrab with an MCP client (example shape):

```json
{
  "mcpServers": {
    "pawgrab": {
      "command": "pawgrab",
      "args": ["mcp"],
      "env": {
        "PAWGRAB_MCP_API_URL": "http://localhost:8000",
        "PAWGRAB_API_KEY": "your-key-if-any"
      }
    }
  }
}
```

## Tools

| Tool | Description | API endpoint |
|------|-------------|--------------|
| `scrape` | Read a page, PDF, Office file or image at a URL as markdown/html/text/json, with links, images, contacts, metadata or your own fields | `POST /scrape` |
| `parse` | Clean raw HTML without fetching | `POST /parse` |
| `parse_file` | Convert a document on the computer the MCP server runs on. Plain text files are refused | `POST /parse/file` |
| `screenshot` | See a page, or an open browser session, as an image | `POST /scrape`, `GET /browser/sessions/{session_id}/screenshot` |
| `agent` | Reach a plain-language goal across pages, with an optional JSON schema. `background: true` returns a job id | `POST /agent`, `POST /agent/jobs` |
| `index_search` | Search pages that were already scraped | `POST /index/search` |
| `search` | Web search + scrape each result | `POST /search` |
| `answer` | Answer a question with citations; needs a language model | `POST /answer` |
| `paper` | Look up a research paper, search inside it, or list related papers | `GET /papers`, `GET /papers/related` |
| `product` | Product fields of a shop page | `POST /product` |
| `extract_site` | Fields of a page on a known site | `POST /extract/site` |
| `brand` | Brand identity, or page design with `view: "styleguide"` | `POST /brand`, `POST /styleguide` |
| `create_monitor` | Watch a page, sitemap, fields or search | `POST /monitors` |
| `check_monitors` | List monitors, or show one with its changes | `GET /monitors`, `GET /monitors/{monitor_id}`, `GET /monitors/{monitor_id}/changes` |
| `control_monitor` | Run, pause, resume or delete a monitor | `/monitors/{monitor_id}` |
| `map_site` | Discover URLs via sitemap or shallow crawl | `POST /map` |
| `crawl` | Start an async crawl job (returns a job id) | `POST /crawl` |
| `crawl_status` | Poll a crawl job, with `page` and `limit` for its results, or `failed_pages: true` for its errors | `GET /crawl/{job_id}`, `GET /crawl/{job_id}/errors` |
| `batch_scrape` | Scrape known URLs in one job (returns a job id) | `POST /batch/scrape` |
| `job_status` | Poll a batch or a background agent run | `GET /batch/{job_id}`, `GET /agent/jobs/{job_id}` |
| `cancel_job` | Stop a crawl, batch or background agent run | `DELETE /crawl/{job_id}`, `DELETE /batch/{job_id}`, `DELETE /agent/jobs/{job_id}` |
| `browser_open` | Open a page that stays open, optionally from a saved profile | `POST /browser/sessions` |
| `browser_act` | Run actions in it and read the page again | `POST /browser/sessions/{session_id}/interact` |
| `browser_close` | End it, saving its profile if asked to | `DELETE /browser/sessions/{session_id}` |

Each tool returns the API's JSON envelope. Transport and HTTP errors are mapped to
`{"error": ..., "code": ...}`.

Text answers are cut to 50,000 characters. `scrape`, `parse`, `parse_file`, `search`, `crawl_status`, `job_status` and `browser_act` take `max_chars`
(1,000 to 200,000) to change that. A cut answer has `"truncated": true`.
