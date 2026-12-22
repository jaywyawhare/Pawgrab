# Deployment

## Docker Compose (Recommended)

```bash
git clone https://github.com/jaywyawhare/Pawgrab.git
cd Pawgrab
cp .env.example .env
# Edit .env and set PAWGRAB_API_KEY; the API does not start without it
docker compose up -d
```

Compose sets `PAWGRAB_REDIS_URL` itself. To run without a key on a private network, set `PAWGRAB_ALLOW_UNAUTHENTICATED=true`.

This starts three services:

### API Server
- **Port:** 8000
- **Memory limit:** 2GB
- **Health check:** Built-in (`/status`)
- **Auto-restart:** `unless-stopped`

### ARQ Worker
- **Purpose:** Processes async crawl and batch jobs
- **Memory limit:** 2GB
- **Max concurrent jobs:** 5 (configurable)
- **Job timeout:** 600s (configurable)

### Redis
- **Purpose:** Job queue, idempotency cache, crawl checkpoints
- **Memory limit:** 256MB
- **When full:** drops expiring data only (`volatile-lru`), never schedules or the queue
- **Not reachable from outside** the Compose network
- **Health check:** Built-in

## Manual Deployment

### Requirements
- Python 3.11+
- Redis (for crawl/batch/idempotency)
- Chromium browser (for JS rendering)

### Setup

```bash
# Install
pip install pawgrab
patchright install chromium

# Start Redis
docker run -d -p 127.0.0.1:6379:6379 redis:7-alpine

# Create a .env file, then set PAWGRAB_API_KEY in it
pawgrab init

# Start API server
pawgrab serve --host 0.0.0.0 --port 8000

# Start worker (in another terminal)
arq pawgrab.queue.worker.WorkerSettings
```

## Reverse Proxy (nginx)

Example nginx configuration:

```nginx
upstream pawgrab {
    server 127.0.0.1:8000;
}

server {
    listen 80;
    server_name scraper.example.com;
    client_max_body_size 25m;
    proxy_read_timeout 180s;

    location / {
        proxy_pass http://pawgrab;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Job watchers of the Firecrawl-compatible API use WebSockets
    location /v2/ {
        proxy_pass http://pawgrab;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # SSE streaming support
    location ~ ^/crawl/.*/stream$ {
        proxy_pass http://pawgrab;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Connection '';
        proxy_http_version 1.1;
        chunked_transfer_encoding off;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }
}
```

## Settings to check in production

```bash
# Required for a public server
PAWGRAB_API_KEY=your-secret-api-key

# Address of the reverse proxy, so that clients get separate rate limits
PAWGRAB_TRUSTED_PROXY_IPS=127.0.0.1

# More pages rendered at once, using more memory
PAWGRAB_BROWSER_POOL_SIZE=5

# Signs webhook requests
PAWGRAB_WEBHOOK_SECRET=another-secret
```

See [Configuration](configuration.md) for every option.

## Health Monitoring

The `/health` endpoint returns component status:

```bash
curl http://localhost:8000/health
```

```json
{
  "status": "ok",
  "version": "0.2.0",
  "checks": {
    "api": "ok",
    "redis": "ok",
    "browser_pool": "ok",
    "memory": "45.2%"
  }
}
```

| Status | HTTP | Meaning |
|---|---|---|
| `ok` | 200 | All checks pass |
| `degraded` | 200 | Scraping works, but something is missing, such as the browser |
| `unhealthy` | 503 | The Redis in `PAWGRAB_REDIS_URL` cannot be reached, so crawls, batches and schedules fail |

Redis is optional. Without `PAWGRAB_REDIS_URL`, plain scrapes work and a missing Redis only makes the status `degraded`.
The `.env` file made by `pawgrab init` may set it; remove the line if you do not run Redis.

Use `/health` to alert or to choose where a load balancer sends traffic. To decide whether to restart a container, use `/status`,
as the Compose file does: it answers 200 whenever the API runs. Neither needs the API key.

## Dashboard

Open `/dashboard` in a browser. The page itself needs no key and holds no data. If the server has a key, enter it under
**Settings**; it is kept until you close the tab.

## Scaling

### Horizontal Scaling
- Run multiple API instances behind a load balancer. Rate limits, usage numbers and [live sessions](interact.md) belong to one process, so send a client's live-session requests to the same instance
- Run multiple workers for higher crawl throughput
- All instances share the same Redis for job coordination

### Vertical Scaling
- Increase `PAWGRAB_BROWSER_POOL_SIZE` for more concurrent browser sessions
- Increase `PAWGRAB_WORKER_MAX_JOBS` for more jobs per worker

## Saving results to disk

With `PAWGRAB_STORAGE_BACKEND=filesystem`, mount the same volume at `PAWGRAB_STORAGE_PATH` in both the `api` and `worker` containers, writable by the container user. Files are never deleted automatically.
