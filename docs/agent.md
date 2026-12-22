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

## How it works

At each step the model picks one tool: `search`, `fetch` or `finish`. This repeats until the
goal is met or the budget runs out. Every fetched page is also saved in the [content index](index-search.md).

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
    { "action": "fetch", "url": "https://example.com/pricing", "reason": "read pricing", "tokens": 420 },
    { "action": "finish", "reason": "schema satisfied" }
  ],
  "total_tokens": 420
}
```

## Example

```bash
curl -X POST http://localhost:8000/agent \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "What is the latest version and its release date?", "urls": ["https://example.com/releases"], "effort": "low"}'
```

Requires an LLM provider (`PAWGRAB_OPENAI_API_KEY`, or another configured provider).
Budgets are tunable via `PAWGRAB_AGENT_STEPS_LOW/MEDIUM/HIGH` and
`PAWGRAB_AGENT_TOKEN_CAP`.
