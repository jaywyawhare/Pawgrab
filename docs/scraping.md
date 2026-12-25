# Scraping Guide

`POST /scrape` returns the content of one URL.

## Basic Scraping

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com"}'
```

By default it returns Markdown and metadata.

## Output Formats

Request any combination of 6 formats:

```json
{
  "url": "https://example.com",
  "formats": ["markdown", "html", "text", "json", "csv", "xml"]
}
```

Only requested formats are populated in the response; the others are `null`.

## JavaScript Rendering

- **Automatic** (default): starts with `curl_cffi` and uses the browser when the page needs JavaScript
- **Force browser**: set `"wait_for_js": true`
- **Skip browser**: set `"wait_for_js": false`

```json
{
  "url": "https://spa-app.example.com",
  "wait_for_js": true,
  "timeout": 30000
}
```

### Waiting

By default Pawgrab decides how long a rendered page needs. To set it yourself:

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/search?q=tea", "wait_until": "load", "wait_for_selector": "#results"}'
```

`wait_until` is `domcontentloaded`, `load` or `networkidle`. `wait_for_selector` waits until an element that matches is visible. Neither is an error when it does not happen within `timeout`: you get the page as it is, with a warning.

## Browser Options

Set how the browser opens the page:

```json
{
  "url": "https://example.com",
  "mobile": true,
  "color_scheme": "dark",
  "block_popups": true,
  "block_ads": true
}
```

| Option | Description |
|---|---|
| `viewport` | `width` (240 to 3840) and `height` (240 to 4320) in CSS pixels |
| `mobile` | Browse as a phone. Size, touch, user agent and fingerprint all describe one device: an iPhone with `PAWGRAB_FINGERPRINT_PLATFORM=macos`, an Android phone with `windows` |
| `color_scheme` | `light` or `dark` |
| `wait_until`, `wait_for_selector` | See [Waiting](#waiting) |
| `block_popups` | Declines cookie banners, or closes or hides them when there is no such button, and closes newsletter popups. It never accepts. Login, payment and age walls stay, with a warning |
| `block_ads` | Blocks requests to ad networks and removes ad slots |
| `screenshot_options`, `pdf_options` | See [Screenshots and PDFs](#screenshots-and-pdfs) |
| `network_urls` | See [Network responses](#network-responses) |

- Any of these makes the browser open the page. Without a browser the answer is `503`, and with `wait_for_js: false` it is `422`.
- `mobile` cannot be combined with `viewport` or `session_id`.
- A page whose wait or capture failed is not cached.
- Crawls and batches take these options in [`scrape_options`](crawling.md#options-for-every-page). `/search` and `/read` do not have them.

## Content Filtering

Control what gets extracted:

```json
{
  "url": "https://example.com",
  "excluded_tags": ["nav", "footer", "aside", "header"],
  "excluded_selector": ".ads, .sidebar, .cookie-banner",
  "css_selector": "article.main-content",
  "word_count_threshold": 20,
  "citations": true
}
```

### BM25 Relevance Filtering

Extract only the most relevant sections:

```json
{
  "url": "https://docs.example.com/api",
  "content_filter": "bm25",
  "content_filter_query": "authentication",
  "fit_markdown_query": "how to authenticate",
  "fit_markdown_top_k": 5
}
```

## Page Outputs

`/scrape` can also return parts of the page as data. All of these are off by default and work without a language model:

| Option | Returns |
|---|---|
| `links` | `links`: `url`, `text`, `rel` and `internal` (stays on the site, subdomains included) |
| `images` | `images`: `url`, `alt`, `width`, `height`, `dimensions` and `source`, one entry per picture in its largest version |
| `image_dimensions` | The same as `images`, and reads the size of images that do not declare one from the first bytes of the file |
| `emails` | `emails`: addresses from `mailto:` links and visible text |
| `phone_numbers` | `phone_numbers`: `number`, `text` as written on the page, and `extension` |
| `page_metadata` | `page_metadata`: `title`, `description`, `language`, `canonical`, `favicon`, `robots`, `keywords`, `open_graph`, `twitter`, `headings`, `json_ld` and `microdata` |
| `parse_rules` | `parsed`: your own fields, see [below](#custom-fields) |
| `raw_html` | `raw_html`: the HTML before cleaning |
| `raw_base64` | `raw_base64`: the original response body with `content_type`, `size` in bytes and `base64` |

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://books.toscrape.com/", "links": true, "images": true, "page_metadata": true}'
```

```json
{
  "links": [
    {"url": "https://books.toscrape.com/catalogue/category/books/travel_2/index.html", "text": "Travel", "rel": [], "internal": true}
  ],
  "images": [
    {
      "url": "https://books.toscrape.com/media/cache/2c/da/2cdad67c44b002e7ead0cc35693c0e8b.jpg",
      "alt": "A Light in the Attic",
      "width": null,
      "height": null,
      "dimensions": null,
      "source": "img"
    }
  ]
}
```

- `css_selector`, `excluded_selector` and `excluded_tags` also limit links, images, contacts and `parse_rules`. `page_metadata` always describes the whole page.
- `dimensions` is `declared` (from the markup), `probed` (from the file) or `null`. `source` is `img`, `background`, `poster` or `svg`.
- A phone number is in international form (`+16175425942`) when its country is known, otherwise its digits are returned as they are.
- Addresses in `open_graph` and `twitter` are returned as the page writes them and can be relative.
- When a browser rendered the page, `raw_html` is the rendered page: popups are already removed and frames are inlined.
- `raw_base64` also works for binary files. Without it, a file that is neither a web page nor a [supported document](documents.md#formats) fails with `502`.

To shape the Markdown instead, set `include_links: false` (keeps only the link text) or `include_images: false`. Both are `true` by default and do not affect the `links` and `images` lists.

### Custom fields

`parse_rules` reads named fields with CSS selectors:

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://books.toscrape.com/",
    "parse_rules": {
      "title": "h1",
      "books": {
        "selector": ".product_pod",
        "multiple": true,
        "rules": {
          "name": "h3 a@title",
          "url": "h3 a@href",
          "price": {"selector": ".price_color", "type": "number"}
        }
      }
    }
  }'
```

```json
{
  "parsed": {
    "title": "All products",
    "books": [
      {
        "name": "A Light in the Attic",
        "url": "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
        "price": 51.77
      }
    ]
  }
}
```

A rule is a selector such as `"h1"`, a selector with an attribute such as `"a@href"`, or an object:

| Field | Description |
|---|---|
| `selector` | CSS selector. Leave it out in a nested rule to read the matched element itself |
| `attribute` | Attribute to read instead of the text. Addresses such as `href` and `src` become absolute |
| `multiple` | `true` returns every match as a list, `false` (default) the first one |
| `rules` | Rules applied inside each match. Cannot be combined with `attribute` or `type` |
| `type` | `string`, `number`, `integer`, `boolean`, `url` or `html` |

A field that matches nothing is `null`, or `[]` with `multiple`. A value that cannot be converted is `null` and adds a warning. `number` reads `1,234.56`, `1.234,56` and `12,34,567`; a single point is always a decimal point, so `1.000` is 1. `integer` drops the fraction.

### Limits

| Output | Limit |
|---|---|
| `links` | 5000, and 1000 characters of text each |
| `images` | 1000 |
| `image_dimensions` | 40 files per page, within 15 seconds |
| `emails`, `phone_numbers` | 500 each |
| `raw_html`, `raw_base64` | 10 MB each; larger ones are left out |
| `parse_rules` | 100 rules in total, nested 5 levels deep; 20,000 values; 10 seconds |
| `page_metadata` | 1000 headings, 200 JSON-LD blocks, about 1 MB of microdata |
| `links` and `page_metadata` together | 10 seconds of reading |

Reaching a limit adds a warning, except for the `page_metadata` counts and the length of link texts. Crawls and batches take the outputs in [`scrape_options`](crawling.md#options-for-every-page); schedules do not have them. [`/parse`](api.md#post-parse) has no `raw_html`, `raw_base64` or `image_dimensions`.

## Rich Captures

These captures need a browser:

```json
{
  "url": "https://example.com",
  "wait_for_js": true,
  "screenshot": true,
  "screenshot_fullpage": true,
  "pdf": true,
  "capture_network": true,
  "capture_console": true,
  "capture_mhtml": true,
  "extract_media": true,
  "capture_ssl": true
}
```

`capture_network` lists every request without bodies. Header values that carry credentials are shown as `[redacted]` there and in `network_responses`.

### Screenshots and PDFs

`screenshot` captures the whole page as PNG, or only the visible part with `screenshot_fullpage: false`. `screenshot_options` changes the area and the image:

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://example.com",
    "screenshot": true,
    "viewport": {"width": 1280, "height": 800},
    "screenshot_options": {"selector": "p", "format": "webp", "quality": 80, "settle_animations": true}
  }'
```

| Field | Description |
|---|---|
| `selector` | Capture only the first visible element that matches |
| `clip` | Capture only a rectangle: `x`, `y`, `width`, `height` in CSS pixels from the top left of the page |
| `format` | `png` (default), `jpeg` or `webp` |
| `quality` | 1 to 100, for `jpeg` and `webp` |
| `settle_animations` | Finish CSS animations and transitions first |

`selector` and `clip` cannot be combined with each other or with `screenshot_fullpage: true`. `monitor` cannot compare WebP images. A `clip` covers at most 40 megapixels. With `viewport`, `mobile` or `screenshot_options`, a page above 40 megapixels is cut there with a warning; WebP images also end at 16,383 pixels a side and JPEG at 65,500.

`pdf_options` sets the paper for `pdf: true`: `format` (`Letter` by default, `Legal`, `Tabloid`, `A3`, `A4`, `A5`) and `landscape`.

```json
{"url": "https://example.com", "pdf": true, "pdf_options": {"format": "A4", "landscape": true}}
```

A failed screenshot or PDF is a warning, not an error, and the rest of the page is still returned.

### Network responses

`network_urls` returns the bodies of responses that the page loads, such as the JSON behind a listing. Give 1 to 10 patterns for the full URL, in which `*` matches any characters:

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/products", "wait_for_selector": ".product", "network_urls": ["*/api/*"]}'
```

```json
{
  "network_responses": [
    {
      "url": "https://example.com/api/products?page=1",
      "method": "GET",
      "resource_type": "fetch",
      "status": 200,
      "headers": {"content-type": "application/json"},
      "content_type": "application/json",
      "body": {"items": [{"id": 1, "name": "Tea"}]},
      "encoding": "json",
      "size": 38,
      "truncated": false
    }
  ]
}
```

`encoding` is `json` (decoded), `text` or `base64`. At most 100 responses are returned, with 2 MB per body and 10 MB in all. A longer text body is cut and `truncated` is `true`; a longer binary body is left out. `error` appears when a body could not be read.

## Page Actions

Automate interactions before extraction:

```json
{
  "url": "https://example.com/login",
  "wait_for_js": true,
  "actions": [
    {"type": "wait_for", "selector": "#login-form"},
    {"type": "type", "selector": "#email", "text": "user@example.com"},
    {"type": "type", "selector": "#password", "text": "password"},
    {"type": "click", "selector": "#submit-btn"},
    {"type": "wait", "amount": 2000},
    {"type": "screenshot"}
  ]
}
```

### Action Types

| Type | Parameters | Description |
|------|-----------|-------------|
| `click` | `selector` | Click an element |
| `type` | `selector`, `text` | Type text into an input |
| `press_key` | `text` | Press a key such as `Enter` |
| `select` | `selector`, `text` | Choose an option by value |
| `check`, `uncheck` | `selector` | Set a checkbox |
| `focus`, `hover` | `selector` | Focus or hover over an element |
| `fill_form` | `form_data` | Fill several fields: selector to value |
| `submit_form` | `selector` | Submit a form |
| `scroll` | `direction`, `amount` | Scroll up/down by pixels |
| `wait` | `amount` | Wait for milliseconds |
| `wait_for` | `selector` | Wait for element to appear |
| `screenshot` | none | Take a mid-action screenshot |
| `execute_js` | `text` | Execute JavaScript code |

## Change Tracking

Monitor content changes over time:

```json
{
  "url": "https://example.com/pricing",
  "monitor": true,
  "monitor_ttl": 86400
}
```

The `diff` field of the response shows what changed since the last scrape. To check a page on a schedule and get a webhook when it changes, create a [monitor](monitors.md).

## Custom Headers & Cookies

```json
{
  "url": "https://example.com",
  "headers": {"Authorization": "Bearer token123"},
  "cookies": {"session": "abc123"}
}
```

To reuse a login, save it once in a [browser profile](browser-sessions.md#profiles) and pass its name as `profile`. For cookies that live at most a day, create a [session](api.md#sessions) and pass `session_id`.

## Files

When the URL returns a PDF, an Office file, an e-book, an image or another supported file, `/scrape` converts it. See [Documents](documents.md).

## Read a page with GET

Put `/r/` in front of an address to get the page as Markdown text. It needs no JSON, so it works in a browser or a shell script:

```bash
curl "http://localhost:8000/r/example.com"
curl "http://localhost:8000/r/https://example.com/list?page=2&_format=text&_selector=main"
```

```
Title: Example Domain
URL: https://example.com/

This domain is for use in documentation examples without needing permission. ...
```

`https://` can be left out. The query string belongs to the page, except these options:

| Option | Same as in `/scrape` |
|---|---|
| `_format` | `formats`; one of `markdown`, `html`, `text` |
| `_selector` | `css_selector` |
| `_exclude` | `excluded_selector` |
| `_main` | `only_main_content` |
| `_js` | `wait_for_js` |
| `_timeout` | `timeout` |
| `_cache_ttl` | `cache_ttl` |
| `_session` | `session_id` |

When the page answered with an HTTP error, the Markdown has a line such as `Status: 404` below the URL. With the header `Accept: application/json` you get the same JSON as from `POST /scrape`. A server with an API key needs it here too. `GET /s/{query}` does the same for [searches](search.md#search-with-get).

## Anti-Bot Evasion

Pages are fetched with the TLS signature of a real browser. After a challenge Pawgrab retries as another browser family, then in the stealth browser. See [Anti-bot evasion](anti-bot.md).

## Response Format

```json
{
  "success": true,
  "url": "https://example.com",
  "warnings": [],
  "metadata": {
    "title": "Example",
    "description": "An example page",
    "language": "en",
    "url": "https://example.com",
    "status_code": 200,
    "word_count": 450
  },
  "markdown": "# Example\n\nContent here...",
  "html": null,
  "text": null,
  "screenshot_base64": null,
  "pdf_base64": null,
  "diff": null
}
```
