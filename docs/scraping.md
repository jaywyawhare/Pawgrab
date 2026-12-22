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

## Rich Captures

Capture screenshots, PDFs, network logs, and more (requires browser):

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

The `diff` field of the response shows what changed since the last scrape.

## Custom Headers & Cookies

```json
{
  "url": "https://example.com",
  "headers": {"Authorization": "Bearer token123"},
  "cookies": {"session": "abc123"}
}
```

## Anti-Bot Evasion

1. **TLS Fingerprinting**: curl_cffi impersonates real browser TLS signatures (Safari, Chrome, Edge)
2. **Challenge Detection**: Detects Cloudflare, reCAPTCHA, hCaptcha, Turnstile, AWS WAF, Akamai, Imperva, DataDome, PerimeterX, Sucuri
3. **Automatic Retry**: On challenge, retries with different browser family
4. **Stealth Browser**: Patchright with spoofed WebGL, canvas, audio, navigator, plugins, and WebRTC
5. **Proxy Rotation**: Route through rotating proxies to avoid IP bans

See [Anti-bot evasion](anti-bot.md).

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
