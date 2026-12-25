# Live interact

Keep a scraped page open and drive it with code actions or an AI prompt, then read
its content or a live screenshot.

To start without a URL, open several pages in turn, choose how long a session lives or save its login, use [browser sessions](browser-sessions.md) instead.

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/scrape/live` | Open a URL and keep the page open; returns a `scrape_id` |
| `POST` | `/scrape/{scrape_id}/interact` | Drive the live page (code actions or AI prompt) |
| `GET`  | `/scrape/{scrape_id}/live.png` | Live screenshot (the `live_view_url` bytes) |
| `DELETE` | `/scrape/{scrape_id}` | Close the session and free the page |

## Start a session

```bash
curl -X POST http://localhost:8000/scrape/live \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/login", "formats": ["markdown"]}'
# -> { "scrape_id": "ab12", "live_view_url": "/scrape/ab12/live.png", ... }
```

## Interact: code mode

```bash
curl -X POST http://localhost:8000/scrape/ab12/interact \
  -H 'Content-Type: application/json' \
  -d '{"mode": "code", "actions": [
        {"type": "type", "selector": "#user", "text": "demo"},
        {"type": "click", "selector": "button[type=submit]"},
        {"type": "wait", "amount": 1000}
      ], "formats": ["markdown"]}'
```

## Interact: AI mode

```bash
curl -X POST http://localhost:8000/scrape/ab12/interact \
  -H 'Content-Type: application/json' \
  -d '{"mode": "ai", "prompt": "accept the cookie banner and open the pricing tab"}'
```

The LLM turns the prompt into page actions. The response has the new content and the
`planned_actions`.

## Limitation

A live page belongs to the API process that opened it. With several API processes, send
follow-up requests to the same one (sticky sessions). Idle sessions are closed after `PAWGRAB_LIVE_SESSION_TTL` seconds (default 300), and any
session after `PAWGRAB_LIVE_SESSION_MAX_LIFETIME` (default 3600). At most `PAWGRAB_LIVE_SESSION_MAX`
(default 20) can be open at once, together with [browser sessions](browser-sessions.md); one more gets `503`.

A page that ends up on a private address is closed and the request gets `400`.
