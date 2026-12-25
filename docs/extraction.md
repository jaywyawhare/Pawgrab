# Extraction Guide

Pawgrab can turn pages into structured data in two ways:

- **[`/agent`](agent.md)** takes a goal in plain language and an optional JSON schema. It can search and open several pages. It needs a language model.
- **`/batch/extract`** runs the same extraction on up to 100 known URLs. It supports a language model, CSS selectors, XPath and regular expressions. It needs Redis and a running worker.

Three options need neither a language model nor a job: [`parse_rules`](scraping.md#custom-fields) on `/scrape` reads your own fields with CSS selectors, [`/product`](site-data.md#product) reads shop pages, and [`/extract/site`](site-data.md#known-sites) reads known sites.

To ask about one page while scraping it, use the `summary`, `question` and `highlights` options of [`/scrape`](scraping.md).

## One goal, any pages

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "Extract all products with name and price",
    "urls": ["https://example.com/products"],
    "effort": "low",
    "schema": {
      "type": "object",
      "properties": {
        "products": {
          "type": "array",
          "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "price": {"type": "number"}}
          }
        }
      }
    }
  }'
```

The result is in `data`, and `sources` lists the pages it came from.

## Many URLs

```bash
curl -X POST http://localhost:8000/batch/extract \
  -H 'Content-Type: application/json' \
  -d '{
    "urls": ["https://example.com/a", "https://example.com/b"],
    "strategy": "css",
    "selectors": {"title": "h1", "price": ".price"}
  }'
```

This returns a `job_id`. Poll `GET /batch/extract/{job_id}` until `status` is `completed` or `failed`.

| `strategy` | Required field | Notes |
|---|---|---|
| `llm` (default) | `prompt` | Optional `json_schema`, or `schema_hint` with an example of the output |
| `css` | `selectors` | Field name to CSS selector |
| `xpath` | `xpath_queries` | Field name to XPath expression |
| `regex` | `patterns` | One regular expression with named groups |

A request without the field its strategy needs is refused with `422`.

### CSS

A selector returns the text of the first match. Use an object to read an attribute or every match:

```json
{
  "title": "h1.product-title",
  "image": {"selector": "img.product", "attribute": "src"},
  "tags": {"selector": ".tag", "all": true}
}
```

For a list of similar items, name the element that repeats:

```json
{
  "container": "div.product",
  "fields": {
    "name": "h2",
    "link": {"selector": "a", "attribute": "href"}
  }
}
```

### XPath

```json
{
  "title": "//h1/text()",
  "links": "//a[@class='product']/@href"
}
```

### Regular expressions

Patterns run on the visible text of the page. Each match becomes one row:

```json
"(?P<currency>[$€])(?P<amount>\\d+\\.\\d{2})"
```

## Language model settings

Set `PAWGRAB_LLM_PROVIDER` to `openai`, `anthropic`, `gemini` or `ollama`, and set that provider's key. See [Configuration](configuration.md#language-models).
