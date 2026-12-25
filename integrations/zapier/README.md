# Pawgrab for Zapier

A Zapier integration for a [Pawgrab](https://github.com/jaywyawhare/Pawgrab) server, built with the Zapier Platform CLI.

| Type | Name |
|---|---|
| Action | Scrape URL, Run Agent, Start Agent Job, Answer Question, Start Crawl |
| Search | Get Crawl, Get Agent Job, Search the Web, Get Product, Get Brand |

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
**Start Crawl** or **Start Agent Job** with a webhook for larger jobs. **Answer Question**, **Get Product** and **Get Brand** give up after 25 seconds, and an
answer cut short by that has `partial` set to true.

## Status

`npm test` runs every action against a local stand-in server. Not yet tested in the Zap editor.
