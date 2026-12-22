# Pawgrab SDKs

| Language | Folder | Install |
|----------|--------|---------|
| Python | [`python/`](python/) | `pip install ./sdk/python` |
| TypeScript / Node | [`typescript/`](typescript/) | `cd sdk/typescript && npm install && npm run build`, then `npm install <path to sdk/typescript>` |

Both are written by hand and cover scraping, crawls, batches, search, map and the agent; the Python one also has sessions
and schedules. Both can wait for a crawl and collect every page of results.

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

CI (`.github/workflows/sdks.yml`) fails when `openapi.json` is out of date, scrapes a page with
the Python SDK and type-checks the TypeScript SDK.

Existing code that uses the official Firecrawl SDK can also talk to Pawgrab: see
[docs/firecrawl-compat.md](../docs/firecrawl-compat.md).
