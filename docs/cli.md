# CLI

```bash
pip install pawgrab
patchright install chromium
```

Settings come from `PAWGRAB_*` environment variables or a `.env` file in the current folder; see [Configuration](configuration.md).

## scrape

```bash
pawgrab scrape https://example.com
pawgrab scrape https://example.com --format text
pawgrab scrape https://example.com --js > page.md
```

Runs the same pipeline as `POST /scrape`, without a server. It obeys `robots.txt`. The content goes to stdout; warnings, errors and logs go to stderr.

| Option | Default | Description |
|---|---|---|
| `--format`, `-f` | `markdown` | `markdown`, `html`, `text`, `json`, `csv` or `xml` |
| `--js` / `--no-js` | automatic | Force or skip browser rendering |
| `--timeout` | `30000` | Timeout in milliseconds |

## agent

```bash
pawgrab agent "Find the pricing tiers" --url https://example.com/pricing --effort low
```

Runs the [agent](agent.md) locally and prints its JSON result. It needs a language model, for example `PAWGRAB_OPENAI_API_KEY`. `--url` can be repeated; without it the agent starts with a web search. `--effort` is `low`, `medium` or `high`.

## serve

```bash
pawgrab serve
pawgrab serve --host 127.0.0.1 --port 9000 --reload
```

Starts the API. `--host` and `--port` default to `PAWGRAB_HOST` and `PAWGRAB_PORT`. To listen on a public address, set `PAWGRAB_API_KEY`, or set `PAWGRAB_ALLOW_UNAUTHENTICATED=true` to confirm that no key is wanted.

Crawls and batches also need a worker and Redis:

```bash
arq pawgrab.queue.worker.WorkerSettings
```

## mcp

```bash
pawgrab mcp --api-url http://localhost:8000
```

Starts the [MCP server](mcp.md) for AI clients.

## init

```bash
pawgrab init --browser
```

Creates a `.env` file and prints an MCP client configuration. An existing `.env` is left alone. `--browser` also installs Chromium; `--dry-run` only shows what would be written.

## doctor

```bash
pawgrab doctor
pawgrab doctor --json
```

Shows which features work with the current configuration.

## openapi

```bash
pawgrab openapi -o openapi.json
```

Writes the OpenAPI schema of the API.
