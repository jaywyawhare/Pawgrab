'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const { after, before, test } = require('node:test');

const zapier = require('zapier-platform-core');

const App = require('../index');

const appTester = zapier.createAppTester(App);
const requests = [];
let server;
let authData;

const answers = {
  '/health/capabilities': { status: 'ok' },
  '/scrape': { success: true, url: 'https://example.com/', markdown: '# Hi' },
  '/agent': { success: true, data: {}, sources: [], steps: [], total_tokens: 1 },
  '/crawl': { job_id: 'abcdefabcdef', status: 'queued', url: 'https://example.com/' },
  '/crawl/abcdefabcdef': { job_id: 'abcdefabcdef', status: 'completed', results: [], has_next: false },
  '/search': { success: true, results: [{ url: 'https://a.com/', success: true }] },
};

before(async () => {
  server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (chunk) => (raw += chunk));
    req.on('end', () => {
      const path = req.url.split('?')[0];
      requests.push({ method: req.method, path, body: raw && JSON.parse(raw) });
      const authorized = req.headers.authorization === 'Bearer secret';
      res.writeHead(authorized ? 200 : 401, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(authorized ? answers[path] : { success: false, error: 'Invalid or missing API key', code: 'invalid_api_key' }));
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  authData = { base_url: `http://127.0.0.1:${server.address().port}/`, api_key: 'secret' };
});

after(() => server.close());

const run = async (action, inputData) => {
  const result = await appTester(action.operation.perform, { authData, inputData });
  return { result, request: requests.at(-1) };
};

test('the connection test accepts the right key and refuses a wrong one', async () => {
  assert.equal((await appTester(App.authentication.test, { authData })).status, 'ok');
  await assert.rejects(appTester(App.authentication.test, { authData: { ...authData, api_key: 'no' } }), /Invalid or missing API key/);
});

test('scrape sends only the fields that were filled in', async () => {
  const { result, request } = await run(App.creates.scrape, { url: 'https://example.com', formats: ['markdown'], css_selector: '' });
  assert.equal(result.markdown, '# Hi');
  assert.deepEqual(request, { method: 'POST', path: '/scrape', body: { url: 'https://example.com', formats: ['markdown'] } });
});

test('agent parses the schema', async () => {
  const { request } = await run(App.creates.agent, { prompt: 'goal', schema: '{"type":"object"}' });
  assert.deepEqual(request.body, { prompt: 'goal', schema: { type: 'object' } });
  await assert.rejects(run(App.creates.agent, { prompt: 'goal', schema: '{' }), /not valid JSON/);
});

test('crawl starts a job and get_crawl reads it', async () => {
  const { result } = await run(App.creates.start_crawl, { url: 'https://example.com', max_pages: 5 });
  const found = await run(App.searches.get_crawl, { job_id: result.job_id });
  assert.equal(found.result[0].status, 'completed');
});

test('search returns one item per page', async () => {
  const { result } = await run(App.searches.web_search, { query: 'q', num_results: 1 });
  assert.equal(result[0].id, 'https://a.com/');
});
