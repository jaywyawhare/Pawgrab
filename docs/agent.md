# Agent

`POST /agent` runs an agent that searches and opens pages until it satisfies a plain-language
goal and, optionally, a JSON schema. It replaces the removed `/extract` endpoint.

## Request

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `prompt` | string | required | The goal, e.g. "find the pricing tiers and monthly cost" |
| `urls` | array | `[]` | Seed URLs; if empty the agent searches the web to find them |
| `schema` | object | null | JSON schema the final `data` must satisfy |
| `effort` | enum | `medium`, or `PAWGRAB_AGENT_DEFAULT_EFFORT` | `low` (3 steps) · `medium` (8) · `high` (20) |
| `max_steps` | int | null | Overrides the effort budget |
| `allowed_domains` | array | `[]` | If set, the agent may only navigate to these domains |
| `timeout` | int | `30000` | Timeout per page in milliseconds |
| `only_urls` | bool | `false` | Read the given `urls` and nothing else: no search, no followed links |
| `max_tokens` | int | null | Stop reading near this many estimated model tokens, 2000 to 5000000, and answer from what was read. It is a target, not a hard cap |
| `max_seconds` | int | null | Time limit for the run, 5 to 7200. The limits of the server still apply |

`prompt` takes up to 20,000 characters, `urls` 100 entries and `schema` 100,000 bytes. `schema` must describe an object. A schema that is not valid is refused with `422` before any page is read when the `jsonschema` package is installed. So is a `max_tokens` that the prompt and schema alone would use up by half.

## How it works

At each step the model picks one tool: `search`, `fetch` or `finish`. It can fetch up to 5 pages at
once, and each page counts as a step. This repeats until the goal is met or the budget runs out. An
answer that does not fit the schema gets one more try, a `repair` step. The agent only opens URLs that
appear in the prompt, in `urls` or in what it has read, unless `allowed_domains` is set. Every fetched page is also saved in the [content index](index-search.md).

The whole run also has a time limit: `timeout` for each allowed step plus one, at least
`PAWGRAB_MAX_TIMEOUT` and at most `PAWGRAB_WORKER_JOB_TIMEOUT`. When it runs out, the agent
answers from the pages it has already read.

## Response

```json
{
  "success": true,
  "data": { "tiers": [{ "name": "Pro", "monthly_usd": 20 }] },
  "sources": ["https://example.com/pricing"],
  "steps": [
    { "action": "fetch", "url": "https://example.com/pricing", "reason": "read pricing", "tokens": 420, "ok": true, "elapsed_ms": 900 },
    { "action": "finish", "reason": "schema satisfied", "ok": true, "elapsed_ms": 2600 }
  ],
  "total_tokens": 420,
  "field_sources": { "tiers": ["https://example.com/pricing"] },
  "partial": null,
  "llm_tokens": 1650,
  "stop_reason": "completed",
  "error": null
}
```

| Field | Description |
|---|---|
| `sources` | Pages that were read |
| `field_sources` | For each top-level field of `data`, the pages it came from, checked against their text |
| `total_tokens` | Estimated tokens of page text |
| `llm_tokens` | Estimated tokens sent to and received from the model |
| `stop_reason` | Why the research ended: `completed`, `step_limit`, `token_limit`, `time_limit`, `invalid_answer` or `llm_error`. `success` can still be `true`, because the agent then answers from what it has read |
| `partial` | The best answer of a failed run. It does not fit the schema |

The run stops when the client disconnects.

## Example

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "What is the latest version and its release date?", "urls": ["https://example.com/releases"], "effort": "low"}'
```

## Jobs

`POST /agent/jobs` runs the agent in the background, so nothing depends on an open connection. It needs Redis and a running worker, takes the same body as `/agent` plus `webhook_url`, and returns `202`:

```bash
curl -X POST http://localhost:8000/agent/jobs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: pricing-1' \
  -d '{"prompt": "Find the price of the Pro plan", "urls": ["https://example.com/pricing"], "max_seconds": 120}'
```

```json
{"job_id": "a1b2c3d4e5f6", "status": "queued", "prompt": "Find the price of the Pro plan", "created_at": 1790000000, "finished_at": null, "error": null}
```

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/agent/jobs` | List jobs, newest first |
| `GET` | `/agent/jobs/{job_id}` | `status`, `steps_taken` and, once the job has ended, `result` with the response shown above |
| `GET` | `/agent/jobs/{job_id}/trace` | The steps so far in `results`, also after a cancelled run |
| `GET` | `/agent/jobs/{job_id}/events` | The steps as they happen, as Server-Sent Events |
| `DELETE` | `/agent/jobs/{job_id}` | Cancel |

`status` is `queued`, `in_progress`, `completed`, `failed` or `cancelled`. Lists take `page` and `limit` (default 50, max 200).

```bash
curl -N http://localhost:8000/agent/jobs/a1b2c3d4e5f6/events
```

```
id: 1
event: step
data: {"action":"fetch","url":"https://example.com/pricing","reason":"seed URL","tokens":420,"ok":true,"elapsed_ms":900}

event: completed
data: {"job_id":"a1b2c3d4e5f6","status":"completed","steps":2,"error":null}
```

The example shows one of the two steps. The stream starts with the first step and ends with `completed`, `failed` or `cancelled`. After a dropped connection, send the last `id` as `Last-Event-ID` to continue from there. A job that lost its worker starts over, with a new trace.

A job may run as long as one worker run, `PAWGRAB_WORKER_JOB_TIMEOUT`, minus some seconds to save the result. Its [webhook](webhooks.md) has `job_type: "agent"` and the number of pages read in `pages_scraped`; fetch the answer with `GET /agent/jobs/{job_id}`.

## Requirements

Requires an LLM provider (`PAWGRAB_OPENAI_API_KEY`, or another configured provider).
`PAWGRAB_AGENT_STEPS_LOW/MEDIUM/HIGH` and `PAWGRAB_AGENT_TOKEN_CAP` set the budgets.
