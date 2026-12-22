# Pawgrab for Zapier

A Zapier integration for a [Pawgrab](https://github.com/jaywyawhare/Pawgrab) server, built with the Zapier Platform CLI.

| Type | Name |
|---|---|
| Action | Scrape URL, Run Agent, Start Crawl |
| Search | Get Crawl, Search the Web |

## Install

You need a Zapier account and Node.js 22.

```bash
cd integrations/zapier
npm install
npm test
npx zapier-platform login
npx zapier-platform register "Pawgrab"
npx zapier-platform push
```

The integration is then available in your own account.

## Connection

- **Server URL**: Zapier runs in the cloud, so the server must be reachable over the internet. `localhost` does not work.
- **API Key**: the server's `PAWGRAB_API_KEY`.

The connection test calls `/health/capabilities`, which needs the key.

## Limits

Zapier stops an action after about 30 seconds. Slow pages, long agent runs and searches with many results can exceed that; use
**Start Crawl** with a webhook for larger jobs.

## What was checked

`npm test` runs every action with Zapier's own test runner against a local stand-in server, and the definition passes
`zapier-platform-schema`. It was not pushed to Zapier or tried in the Zap editor, and `zapier-platform validate` was not run.
