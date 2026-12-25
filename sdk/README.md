# Pawgrab SDKs

| Language | Folder | Install |
|----------|--------|---------|
| Python | [`python/`](python/) | `pip install ./sdk/python` |
| TypeScript / Node | [`typescript/`](typescript/) | `cd sdk/typescript && npm install && npm run build`, then `npm install <path to sdk/typescript>` |

Both are written by hand and cover scraping, parsing HTML and documents, crawls, batches, map, search, answers with
citations, research papers, the agent and its jobs, browser sessions and profiles, brands and logos, products, site
parsers, monitors, API keys, the activity log, queue status and webhook deliveries; the Python one also has sessions and
schedules. Both can wait for a crawl and collect every page of results, wait for a monitor run or an agent job, and
stream downloads and agent events.

## Other languages

`openapi.json` describes the whole native API, so
[openapi-generator](https://openapi-generator.tech/docs/installation) can create a client for
most languages. The script below does this for Python, TypeScript, Go, Rust, Java, Ruby, PHP,
C# and Elixir and writes each one to `sdk/<language>/generated`. Generated clients are not
kept in this repository.

```bash
# update the schema only
python -m pawgrab.openapi > sdk/openapi.json

# generate every client (needs openapi-generator-cli on PATH)
./sdk/generate.sh
```

When an endpoint or option changes, update both clients by hand. `tests/test_sdk.py` compares their types and requests with
`openapi.json`, and fails when a route has no Python method and is not listed in `NOT_IN_THE_SDK`.

CI (`.github/workflows/sdks.yml`) fails when `openapi.json` is out of date, scrapes a page with
the Python SDK and type-checks the TypeScript SDK.
