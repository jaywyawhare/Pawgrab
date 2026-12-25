# Brand and style guide

Three endpoints read a company's identity from its own website:

- `POST /brand`: name, logos, colors, fonts, social profiles and contact details
- `POST /styleguide`: the typography, colors, spacing and components of one page
- `GET /logo/{domain}`: the best logo as an image

They work without a language model. With a browser, styles are measured on the rendered page in light mode (`method: "computed"`). Without one they are read from the stylesheets (`method: "css"`), with lower confidence and a warning.

## Brand

```bash
curl -X POST http://localhost:8000/brand \
  -H 'Content-Type: application/json' \
  -d '{"domain": "python.org"}'
```

Give exactly one of:

| Field | Description |
|---|---|
| `domain` | A domain; its homepage is read |
| `url` | A page to read instead of a homepage |
| `email` | A work address; only its domain is used. Free and disposable mail providers are refused with `422` |

Options: `timeout` (ms, default 60000, 5000 to 120000) and `cache_ttl` (seconds, `0` skips the cache, up to 2592000).

```json
{
  "success": true,
  "domain": "python.org",
  "url": "https://www.python.org/",
  "method": "css",
  "name": {"value": "Python.org", "source": "og:site_name", "confidence": 0.93},
  "industry": null,
  "logos": [
    {
      "url": "https://www.python.org/static/img/python-logo.png",
      "type": "logo",
      "format": "png",
      "width": 580,
      "height": 164,
      "background": "dark",
      "colors": ["#e4e4e4", "#dbdbdb", "#3e7bac"],
      "source": "header",
      "confidence": 0.9
    }
  ],
  "colors": [{"hex": "#2b5b84", "role": "primary", "sources": ["button", "page"], "confidence": 0.55}],
  "socials": [{"platform": "x", "url": "https://twitter.com/ThePSF", "source": "footer or header link", "confidence": 0.8}],
  "links": {"about": "https://www.python.org/about/"},
  "warnings": ["No browser measurements: styles were read from stylesheets and may miss what scripts change"],
  "cache_hit": false
}
```

This example is shortened. The full response also has:

| Field | Content |
|---|---|
| `description`, `slogan`, `language`, `social_image` | `value`, `source` and `confidence`, or `null` |
| `industry` | The same shape. Set only when the site states it, or when a configured language model backs it with a quote from the page |
| `fonts` | `family`, `source` (`google`, `adobe`, `hosted` or `null`), `used_for`, and the font files in `faces` |
| `contacts` | `kind` (`email` or `phone`), `value`, `source`, `confidence`, `page_url`; at most 10 |
| `address` | `formatted`, `street`, `city`, `region`, `postal_code`, `country`, `source`, `confidence`, `page_url` |

A missing value is `null` or an empty list, never a guess. With `domain` or `email`, the site's contact and imprint pages are also read when contact details or the address are missing. With `url`, only that page is read.

- `logos` lists the best one first. `background` is the background the image can be read on: `light`, `dark`, `any`, or `null` when its pixels could not be decoded, as with WebP and AVIF.
- The `url` of an external SVG is the site's original file, which may contain scripts. Use `/logo` for a cleaned copy.
- Sites on a shared host, such as `name.github.io`, are treated as separate brands.

## Style guide

```bash
curl -X POST http://localhost:8000/styleguide \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.python.org/"}'
```

Give exactly one of `domain` or `url`. `timeout` and `cache_ttl` work as above.

| Field | Content |
|---|---|
| `mode` | `light`, `dark` or `null` |
| `typography` | Styles for `h1` to `h6`, `body` and `link`, as far as the page uses them: `font_family`, `font_stack`, `font_size`, `font_weight`, `line_height`, `letter_spacing`, `text_transform`, `color`, `samples`, `confidence` |
| `colors`, `fonts` | As in `/brand` |
| `spacing`, `radii`, `shadows` | `value` and how often the page uses it, `count` |
| `components` | `button_primary`, `button_secondary`, `input` and `card`: the text style plus `background_color`, `background_image`, `border`, `border_radius`, `padding`, `box_shadow`, and `css` with ready-to-use declarations |

The response also has `domain`, `url`, `method`, `warnings` and `cache_hit`.

## Logo

```bash
curl "http://localhost:8000/logo/python.org?background=dark" -o logo.png
```

| Query parameter | Default | Description |
|---|---|---|
| `type` | best of both | `logo` or `icon` |
| `background` | `light` | Background you will show it on: `light` or `dark` |

The body is the image. `Content-Type` gives its format, `X-Logo-Type` and `X-Logo-Source` say what was found and where, and `X-Logo-Background` is `light`, `dark`, `any` or `unknown`. SVG files are rebuilt without scripts, event handlers and outside references. When `PAWGRAB_API_KEY` is set this endpoint needs the key too, so an `<img>` tag cannot load it directly.

## Errors and limits

| Status | Reason |
|---|---|
| 400 | The address is private |
| 403 | Blocked by `robots.txt` |
| 404 | `/logo` only: the site has no usable logo |
| 422 | Invalid domain, not exactly one target, or a free mail address |
| 502 | The site could not be read, is protected against bots, or did not return a web page |
| 504 | The time limit passed; `/logo` has a fixed limit of 60 seconds |

- Answers are cached in Redis for `PAWGRAB_BRAND_CACHE_TTL` seconds (default 7 days). An answer with warnings is kept for at most one hour.
- A call loads a page and its assets, which can take 40 seconds or more. Set your client's timeout accordingly.
- Stylesheets, images and manifests are downloaded from the server's own address, not through the proxy pool.
