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
needs the same key in its own environment and sends it as a `Bearer` token.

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
| `scrape` | Scrape a URL to markdown/html/text/json | `POST /scrape` |
| `parse` | Clean raw HTML without fetching | `POST /parse` |
| `agent` | Reach a plain-language goal across pages, with an optional JSON schema | `POST /agent` |
| `index_search` | Search pages that were already scraped | `POST /index/search` |
| `search` | Web search + scrape each result | `POST /search` |
| `map_site` | Discover URLs via sitemap or shallow crawl | `POST /map` |
| `crawl` | Start an async crawl job (returns a job id) | `POST /crawl` |
| `crawl_status` | Poll a crawl job, with `page` and `limit` for its results | `GET /crawl/{job_id}` |

Each tool returns the API's JSON envelope. Transport and HTTP errors are mapped to
`{"error": ..., "code": ...}`.
