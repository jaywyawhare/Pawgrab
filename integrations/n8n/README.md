# n8n-nodes-pawgrab

n8n node for a [Pawgrab](https://github.com/jaywyawhare/Pawgrab) server.

| Resource | Operations |
|---|---|
| Page | Scrape, Get Product, Map |
| Brand | Get |
| Crawl | Start, Get |
| Search | Search Web, Search Index, Answer Question (the server needs a language model) |
| Agent | Run, Start Job, Get Job (the server needs a language model) |

## Install

The package is not on npm, so it needs a self-hosted n8n. Build it:

```bash
cd integrations/n8n
npm install
npm run build
```

Then copy `dist` to the n8n server, set `N8N_CUSTOM_EXTENSIONS` to its path there, and restart n8n. For Docker, n8n's guide
[Install private nodes](https://docs.n8n.io/connect/create-nodes/deploy-your-node/install-private-nodes) has a ready Dockerfile.

To try it in a local n8n instead, run `npm run dev`.

## Credentials

Create a **Pawgrab API** credential:

- **Base URL**: the server's address as n8n reaches it, for example `http://api:8000` inside one Compose network.
- **API Key**: the server's `PAWGRAB_API_KEY`. Leave it empty if the server has none.

The connection test calls `/health/capabilities`, which needs the key.

## Crawls

**Start** returns a `job_id` at once. Either set the **Webhook URL** option to the address of a Webhook node, or use
**Wait** and **Get** until `status` is `completed`, `failed` or `cancelled`. **Get** returns 50 results a page; `has_next` says
whether there are more.

## What was checked

The node compiles against `n8n-workflow` and passes the rules of n8n's own linter. Every operation except **Get Product**,
the brand **Get**, **Answer Question** and the agent's **Start Job** and **Get Job** was run through `n8n-core` against a stand-in
server that recorded the requests. Those, the options of **Search Web** and **Map**, the sitemap, query string and profile options of
**Start**, and the browser, document, page output and parse rule options of **Scrape** were only compiled and linted. It was not tried
in the n8n editor.

n8n only verifies nodes under the MIT licence, so this node cannot be listed as verified.
