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

Page data can be added to the output. With any of these options the command prints one JSON object; add `--format` to include the content.

| Option | Prints |
|---|---|
| `--links`, `--images`, `--emails`, `--phones` | What the page has of these |
| `--image-dimensions` | Images, reading missing sizes from the files |
| `--metadata` | Open Graph and Twitter tags, headings, JSON-LD and microdata |
| `--raw-html` | The HTML before cleaning |
| `--rules` | [Your own fields](scraping.md#custom-fields), as JSON or `@file` |

`--drop-links` and `--drop-images` remove links and images from the Markdown.

These options need a browser, except `--profile`, `--pages` and `--ocr`:

| Option | Description |
|---|---|
| `--screenshot`, `--pdf` | Save a `.png`, `.jpg` or `.webp` picture, or a PDF, to this file |
| `--screenshot-selector`, `--full-page` / `--visible-part`, `--quality` | What the screenshot shows, and its compression |
| `--paper`, `--landscape` | Paper of the PDF |
| `--viewport 1280x800`, `--mobile`, `--color-scheme` | How the browser presents itself |
| `--wait-until`, `--wait-for` | Page state or CSS selector to wait for |
| `--block-popups`, `--block-ads` | Close cookie banners and newsletter popups, block ads |
| `--network-url` | Print the responses whose URL matches this pattern |
| `--profile` | Saved [browser profile](browser-sessions.md#profiles) to use; needs Redis |
| `--pages`, `--ocr` | Which pages to read, and how to read scans, when the URL is a [file](documents.md) |

They work as in [`/scrape`](scraping.md#browser-options).

```bash
pawgrab scrape https://example.com --links --metadata
pawgrab scrape https://example.com --rules '{"title": "h1"}'
pawgrab scrape https://example.com --screenshot page.png --mobile
```

## parse and formats

```bash
pawgrab parse report.pdf --pages 1-5
pawgrab parse scan.png --ocr local --format text
pawgrab formats
```

`parse` converts a [document](documents.md) on disk, or one from stdin with `-`. `--whole-page` keeps everything in an HTML file, and `--json` prints the whole response with each page on its own. `formats` lists what this installation can read.

## map

```bash
pawgrab map https://example.com --include-path "^/blog/" --limit 100
```

Prints the [URLs of a site](crawling.md), one per line. Other options: `--search`, `--sitemap`, `--exclude-path`, `--subdomains`, `--ignore-query`, `--details` (titles and dates, as JSON) and `--json`.

## search

```bash
pawgrab search "vector databases" --vertical papers --limit 5
```

Runs [`/search`](search.md) and prints JSON. It returns links and descriptions; `--scrape` adds the Markdown of each page and `--highlights` the matching passages. Other options: `--also` (another query, up to 4), `--type` (with `--vertical developer`), `--page`, `--time-range`, `--from`, `--to`, `--sort`, `--region`, `--include-domain` and `--exclude-domain`.

## answer

```bash
pawgrab answer "Which Python versions are still supported?" --depth fast
```

Prints an [answer](search.md) with numbered citations. It needs a language model. `--url` names pages to read first, `--depth` is `fast`, `standard` or `deep`, `--schema` asks for structured data, and `--json` prints the whole response. The domain, time and region options of `search` work too.

## paper

```bash
pawgrab paper arxiv:1706.03762 --query "positional encoding"
pawgrab paper arxiv:1706.03762 --related citations --limit 20
```

Looks up a research paper, the passages in it that match a query, or its related papers (`similar`, `citations` or `references`).

## brand, styleguide and logo

```bash
pawgrab brand example.com
pawgrab styleguide https://example.com/pricing
pawgrab logo example.com --out logo.svg
```

Print the [brand identity or page design](brand.md) as JSON, or save the logo. `brand` also takes a work email address. `--fresh` skips the cache. `logo` has `--type logo` or `icon` and `--background light` or `dark`; `--out -` writes to stdout.

## product, site and sites

```bash
pawgrab product https://example.com/products/42
pawgrab site https://pypi.org/project/httpx/
pawgrab sites
```

Print the [fields of a product page or a known site](site-data.md) as JSON. `sites` lists the pages that `site` can read. `site --limit` sets the most items of a list, and `product --language de-DE` the language to ask for.

## monitors

```bash
pawgrab monitors create https://example.com/pricing --every 60 --webhook https://example.com/hook
pawgrab monitors list
pawgrab monitors changes 3f9c2a7b1d4e
```

Manages [monitors](monitors.md): `create`, `list`, `show`, `changes`, `runs`, `run`, `update`, `pause`, `resume` and `delete`. Unlike the commands above, it calls a running API, which also needs a worker. Set the address with `pawgrab monitors --api-url <url> list` or `PAWGRAB_MCP_API_URL`, and the key with `PAWGRAB_API_KEY`. `pawgrab monitors create --help` lists the options of each monitor type.

## agent

```bash
pawgrab agent "Find the pricing tiers" --url https://example.com/pricing --effort low
```

Runs the [agent](agent.md) locally and prints its JSON result. It needs a language model, for example `PAWGRAB_OPENAI_API_KEY`. `--url` can be repeated; without it the agent starts with a web search. `--effort` is `low`, `medium` or `high`. `--schema` takes a JSON schema as text or `@file`. `--allowed-domain`, `--only-urls`, `--max-tokens` and `--max-seconds` limit the run.

## Commands for a running server

The commands below call a running API, like `monitors`. Set the address with `PAWGRAB_MCP_API_URL`, or with `--api-url` right after the first word (`pawgrab crawl --api-url <url> list`), and the key with `PAWGRAB_API_KEY`. Lists are tables; `--json` prints the response instead, and `--page` and `--limit` (at most 100) select a part.

### crawl, batch and agent-jobs

```bash
pawgrab crawl start https://example.com --limit 200 --include-path "^/docs/" --wait
pawgrab crawl download a1b2c3d4e5f6 --out pages.ndjson
pawgrab batch start --file urls.txt --scrape-options '{"links": true}'
pawgrab agent-jobs start "Find the price of the Pro plan" --url https://example.com/pricing
pawgrab agent-jobs trace a1b2c3d4e5f6
```

| Command | Subcommands |
|---|---|
| `crawl` | `start`, `preview`, `list`, `status`, `results`, `errors`, `download`, `cancel` |
| `batch` | `start`, `status`, `results`, `errors`, `download`, `cancel` |
| `agent-jobs` | `start`, `list`, `show`, `trace`, `cancel` |

`start` prints the job ID. With `--wait` it waits for the end, prints the status and exits with 1 unless the job completed. `--webhook` sets a [webhook](webhooks.md). The other options are those of [crawls and batches](crawling.md) and [agent jobs](agent.md#jobs); `--help` lists them.

### sessions and profiles

```bash
pawgrab sessions open https://example.com/login --profile shop --save-profile
pawgrab sessions act a1b2c3d4e5f60718 '[{"type": "click", "selector": "#next"}]'
pawgrab sessions screenshot a1b2c3d4e5f60718 --out page.png
pawgrab sessions close a1b2c3d4e5f60718
pawgrab profiles list
```

Control a [browser session](browser-sessions.md): `open`, `list`, `show`, `act`, `screenshot` and `close`. `act` also takes `--url` and `--prompt`. `profiles` has `list`, `show`, `save` and `delete`.

### keys, activity and queue

```bash
pawgrab keys create "price checker" --scope scrape --allow-domain example.com --expires-in-days 90
pawgrab keys revoke 0a1b2c3d4e5f
pawgrab activity --errors --host example.com
pawgrab queue
```

`keys` (`create`, `list`, `revoke`) manages [API keys](access.md) and needs the admin key. `activity` lists the latest requests, and `queue` shows whether a worker runs and its jobs. For these two, `--api-url` goes after the command.

### webhooks

```bash
pawgrab webhooks test https://example.org/hook
pawgrab webhooks list --status failed
pawgrab webhooks redeliver a1b2c3d4e5f60718
```

Tests a receiver, and lists (`list`), shows (`show`) and repeats (`redeliver`) [deliveries](webhooks.md#delivery-log).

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

## Exit codes

A failed command exits with 1 and prints the reason to stderr. An invalid option exits with 2.

## openapi

```bash
pawgrab openapi -o openapi.json
```

Writes the OpenAPI schema of the API.
