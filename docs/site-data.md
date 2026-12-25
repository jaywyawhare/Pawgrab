# Product and site data

Two endpoints return structured fields without a language model:

- `POST /product` reads the product of a shop page from the data the page publishes about itself.
- `POST /extract/site` reads known public pages, such as packages, apps, questions and posts, with a parser made for each site.

To read your own fields from other pages, use [`parse_rules`](scraping.md#custom-fields) or a [language model](extraction.md).

## Product

```bash
curl -X POST http://localhost:8000/product \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://scrapeme.live/shop/Bulbasaur/"}'
```

```json
{
  "success": true,
  "url": "https://scrapeme.live/shop/Bulbasaur/",
  "is_product_page": true,
  "product": {
    "name": "Bulbasaur",
    "brand": null,
    "description": "Bulbasaur can be seen napping in bright sunlight. ...",
    "price": 63.0,
    "price_high": null,
    "list_price": null,
    "currency": "GBP",
    "availability": "in_stock",
    "rating": null,
    "best_rating": null,
    "review_count": null,
    "sku": "4391",
    "gtin": null,
    "mpn": null,
    "images": ["https://scrapeme.live/wp-content/uploads/2018/08/001.png"],
    "variants": []
  },
  "sources": {"name": "json_ld", "price": "json_ld", "currency": "json_ld"},
  "reason": null,
  "warnings": []
}
```

| Option | Default | Description |
|---|---|---|
| `wait_for_js` | `null` | `true` renders the page, `false` never does. By default it is rendered when it needs JavaScript, or once more when the HTML names a product without a price |
| `timeout` | `30000` | Milliseconds, 1000 to 120000 |
| `headers`, `cookies` | none | Sent to the shop. Use `Accept-Language` or a localization cookie to choose the market. Credentials are not sent to another host |

- `price` is the current price, and the lowest one when variants differ; `price_high` is then the highest. `list_price` is the price before a discount. `0` is a valid price.
- `availability` is `in_stock`, `limited`, `preorder`, `backorder`, `made_to_order`, `in_store_only`, `out_of_stock`, `discontinued`, `reserved` or `null`.
- `variants` (at most 250) have `id`, `name`, `sku`, `gtin`, `price`, `list_price`, `currency`, `availability`, `options`, `image` and `url`. At most 50 images are returned.
- `sources` says where each field came from: `shopify` (the shop's own product JSON), `json_ld`, `microdata`, `embedded_state` or `opengraph`, trusted in that order.

Nothing is guessed from the visible text. A price that could be in cents or in whole units is left out with a warning. A page that is not about one product returns `200` with `is_product_page: false`, `product: null` and a `reason`. This also happens for product pages that publish no structured data.

**Errors:** 400 (private address), 403 `robots_blocked`, 404 `resource_not_found` (the page does not exist), 502 `fetch_failed`, 504 `timeout`.

## Known sites

```bash
curl -X POST http://localhost:8000/extract/site \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://pypi.org/project/requests/", "limit": 5}'
```

```json
{
  "success": true,
  "url": "https://pypi.org/project/requests/",
  "parser": "pypi_package",
  "data": {"name": "requests", "version": "2.34.2", "summary": "Python HTTP for Humans."}
}
```

`data` is shortened here; its fields depend on the parser. `GET /extract/sites` lists the parsers with a description and an example URL.

| Option | Default | Description |
|---|---|---|
| `parser` | best match | Name of the parser to use when several handle the URL |
| `limit` | `50` | Most list items to return, 1 to 500. Some parsers have a lower cap |

| Parser | Page | Main fields | Most items |
|---|---|---|---|
| `appstore_app` | App Store app | `name`, `developer`, `price`, `rating`, `version`, `release_notes`, `screenshots` | |
| `appstore_reviews` | The same with `?see-all=reviews`, or any app page with `parser` set | `reviews`: `rating`, `title`, `text`, `author`, `version` | 500 |
| `google_play_app` | Google Play app | `name`, `developer`, `price`, `rating`, `downloads`, `updated_at` | |
| `pypi_package` | PyPI project | `version`, `license`, `dependencies`, `files`, `vulnerabilities` | 500 files |
| `npm_package` | npm package | `version`, `license`, `dependencies`, `dist_tags`, `weekly_downloads` | |
| `crate` | crates.io crate | `version`, `license`, `features`, `downloads` | |
| `docker_image` | Docker Hub image | `readme`, `pulls`, `stars`, `tags` | 100 tags |
| `github_repo` | GitHub repository | As in [`/github`](api.md#post-github) | |
| `hackernews_item` | Hacker News story or comment | `title`, `link`, `score`, `comments` | 500 |
| `hackernews_list` | Front page, newest, best, ask, show or jobs; `?p=N` for later pages | `items`: `rank`, `title`, `link`, `score`, `comment_count` | 100 |
| `stackexchange_question` | Question on a Stack Exchange site | `title`, `body_text`, `tags`, `score`, `answers` | 100 |
| `wikipedia_article` | Wikipedia article in any language | `summary`, `sections`, `coordinates`, `categories`, `wikidata_id` | 500 categories |
| `arxiv_paper` | arXiv paper | `title`, `authors`, `abstract`, `categories`, `doi`, `pdf_url` | |
| `openstreetmap_place` | OpenStreetMap object or search URL | `places`: `display_name`, `latitude`, `longitude`, `address`, `opening_hours`; `attribution` | 10 |
| `bluesky_post` | Bluesky post | `text`, `author`, `likes`, `replies` | 500 |
| `bluesky_profile` | Bluesky profile | `handle`, `description`, `followers`, `posts` | 100 |
| `mastodon_post` | Public post on any Mastodon server | `text`, `author`, `boosts`, `replies` | 500 |
| `reddit` | Reddit post or listing | As in [`/reddit`](api.md#post-reddit) | 100 |
| `youtube_transcript` | YouTube video | As in [`/transcript`](api.md#post-transcript) | |
| `feed` | RSS or Atom feed, also `.atom` and `.rss` URLs on GitHub and Reddit | As in [`/feed`](api.md#post-feed) | 500 |

Comments and replies are nested in `replies`, at most 6 levels deep, and all levels count towards `limit`.

### Limits

- Most parsers use the site's public API without an account, so its rate limits apply to your server. `429` means the site is limiting it.
- Requests to OpenStreetMap, crates.io and arXiv are spaced out to follow their policies, separately in each API process. Place results are kept for a day.
- Set `PAWGRAB_API_USER_AGENT` to a name with a contact address; the OpenStreetMap and crates.io policies ask for one. `PAWGRAB_NOMINATIM_URL` selects your own geocoding server.
- `downloads`, `updated_at` and the notes about ads and purchases of a Google Play app are only read from English pages.
- Reddit and YouTube often refuse requests from data centers. That gives a `502`.

**Errors:** 400 (private address), 403 (blocked by `robots.txt`, or a Bluesky account that is only visible when signed in), 404 `resource_not_found`, 422 (no parser handles the URL), 429 `rate_limited`, 502 `fetch_failed` or `extraction_failed` (the site failed or changed its format), 503 (`openstreetmap_place` with an empty `PAWGRAB_NOMINATIM_URL`), 504 `timeout` (60 seconds).
