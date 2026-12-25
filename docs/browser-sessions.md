# Browser sessions and profiles

A browser session is an open browser page that you control request by request. A profile stores the cookies and local storage of a login, to use again in later sessions, scrapes and crawls.

Sessions need a running browser. Profiles need Redis.

## Open a session

```bash
curl -X POST http://localhost:8000/browser/sessions \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/login", "ttl": 900, "idle_ttl": 120}'
```

```json
{
  "success": true,
  "id": "a1b2c3d4e5f60718",
  "title": "Sign in",
  "current_url": "https://example.com/login",
  "markdown": "# Sign in\n\n...",
  "html": null,
  "text": null,
  "expires_at": 1790000900,
  "screenshot_url": "/browser/sessions/a1b2c3d4e5f60718/screenshot"
}
```

| Field | Default | Description |
|---|---|---|
| `url` | none | Page to open first. Without it, `{}` opens a blank page |
| `formats` | `["markdown"]` | How to return the page: `markdown`, `html` or `text` |
| `timeout` | `30000` | Milliseconds to load the first page |
| `ttl` | the server's limit | Seconds until the session ends, however busy it is, 30 to 86400. Never longer than `PAWGRAB_LIVE_SESSION_MAX_LIFETIME` (3600) |
| `idle_ttl` | `PAWGRAB_LIVE_SESSION_TTL` (300) | Seconds without a request until the session ends, 10 to 3600 |
| `profile` | none | Saved profile to start from |
| `save_profile` | `false` | Save cookies and local storage back to `profile` when the session ends |

## Control the page

```bash
curl -X POST http://localhost:8000/browser/sessions/a1b2c3d4e5f60718/interact \
  -H 'Content-Type: application/json' \
  -d '{"actions": [
        {"type": "type", "selector": "#user", "text": "demo"},
        {"type": "type", "selector": "#password", "text": "secret"},
        {"type": "click", "selector": "button[type=submit]"},
        {"type": "wait_for", "selector": "#account"}
      ]}'
```

The [actions](api.md#page-actions) are those of `/scrape`, up to 100 in a request. `url` opens another page before they run. `formats` and `timeout` work as above. The response is the page as it is now, with `action_warnings` for actions that failed.

With a language model, describe the task instead. The actions it chose, 20 at most, are in `planned_actions`:

```bash
curl -X POST http://localhost:8000/browser/sessions/a1b2c3d4e5f60718/interact \
  -H 'Content-Type: application/json' \
  -d '{"mode": "ai", "prompt": "open the billing page"}'
```

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/browser/sessions` | Open sessions, newest first, and the `limit` |
| `GET` | `/browser/sessions/{session_id}` | `current_url`, `expires_at`, `busy` and more. It does not extend the idle time |
| `POST` | `/browser/sessions/{session_id}/interact` | Run actions or a prompt |
| `GET` | `/browser/sessions/{session_id}/screenshot` | PNG of the visible page |
| `DELETE` | `/browser/sessions/{session_id}` | End the session. `profile_saved` tells whether its profile was written |

A session runs one interaction at a time; others wait for it. If the page freezes, the interaction ends with `502` some seconds after `timeout`.

## Profiles

To save a login, open a session with a profile name and `save_profile`, sign in, and end the session:

```bash
curl -X POST http://localhost:8000/browser/sessions \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/login", "profile": "shop", "save_profile": true}'

# sign in with /interact, then

curl -X DELETE http://localhost:8000/browser/sessions/a1b2c3d4e5f60718
```

The profile is created when it does not exist. It is also saved when the session expires. Only one session at a time can save to a profile: a second one gets `409` with `profile_busy`. Sessions that only read the profile are not limited.

You can also store cookies and local storage that you already have:

```bash
curl -X PUT http://localhost:8000/browser/profiles/shop \
  -H 'Content-Type: application/json' \
  -d '{
    "cookies": [{"name": "sid", "value": "abc123", "domain": ".example.com", "secure": true, "http_only": true}],
    "local_storage": {"https://example.com": {"token": "xyz"}},
    "description": "Test account"
  }'
```

```json
{
  "name": "shop",
  "description": "Test account",
  "domains": ["example.com"],
  "cookie_count": 1,
  "local_storage_count": 1,
  "size_bytes": 238,
  "encrypted": false,
  "in_use": false,
  "created_at": 1790000000,
  "saved_at": 1790000000
}
```

`PUT` replaces the whole profile. A cookie has:

| Field | Default | Description |
|---|---|---|
| `name`, `value` | required | At most 4096 bytes together |
| `domain` | required | Host that gets the cookie. A leading dot includes its subdomains |
| `path` | `/` | Path that gets the cookie |
| `expires` | `-1` | Unix time in seconds, not milliseconds. `-1` keeps the cookie as long as the profile |
| `http_only`, `secure` | `false` | As in a browser |
| `same_site` | `Lax` | `Strict`, `Lax` or `None`; `None` needs `secure` |

Cookies and origins that a browser would refuse get `422`.

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/browser/profiles` | List, last saved first. Query params: `page`, `limit` (default 50, max 200) |
| `GET` | `/browser/profiles/{name}` | One profile |
| `DELETE` | `/browser/profiles/{name}` | Delete it. `409` while a session saves to it |

No endpoint returns the cookies or storage values.

### Use a profile

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/orders", "profile": "shop"}'
```

- `/scrape` opens the page in the browser with the profile. With `wait_for_js: false`, or without a browser, it sends only the cookies that match the URL.
- `/crawl` takes `profile` too, and uses it on every page. Batches take it in `scrape_options`.
- `profile` and `session_id` cannot be combined in `/scrape`.
- Scrapes and crawls read a profile but never change it.
- Pages fetched with a profile are never put in the shared cache or the content index.

### Encryption

Set `PAWGRAB_PROFILE_ENCRYPTION_KEY` to encrypt profiles in Redis with AES-256-GCM. Without it they are stored as plain text, and anyone who can read Redis can use the logins. A profile that was saved under another key answers `409` with `profile_unreadable`; save it again. Setting a key does not encrypt older profiles until they are saved again.

## Limits

- `PAWGRAB_LIVE_SESSION_MAX` sessions (20) can be open at once in each server process, [live pages](interact.md) included. One more gets `503`.
- A session lives in the process that opened it. With several API processes, send its requests to the same one (sticky sessions).
- Up to 500 profiles of 2 MB each for one API key, 1000 cookies and 100 origins in a `PUT`. Names have 1 to 64 letters, digits, `.`, `_` or `-`, and start with a letter or digit.
- Sessions and profiles belong to the [API key](access.md) that created them. Other keys get `404`, except for the admin key, which can use the sessions of all keys. Revoking a key deletes its profiles.
- A page that ends up on a private address is closed without saving its profile, and the request gets `400`.

## Errors

| Status | Code | Reason |
|---|---|---|
| 400 | `validation_error` | The URL is a private address |
| 403 | `robots_blocked` | Blocked by `robots.txt` |
| 404 | `session_expired` | The session ended or never existed |
| 404 | `resource_not_found` | No profile with this name |
| 409 | `profile_busy` | Something else is writing to the profile |
| 409 | `profile_unreadable` | The profile was encrypted with another key |
| 502 | `fetch_failed` | The page could not be loaded, or froze |
| 503 | `browser_unavailable` | No browser, or too many open sessions |
| 503 | `llm_unavailable` | `mode: "ai"` without a language model |
| 503 | `queue_unavailable` | Redis cannot be reached |
