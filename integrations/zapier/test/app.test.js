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
  '/agent/jobs': { job_id: 'fedcbafedcba', status: 'queued', prompt: 'goal' },
  '/agent/jobs/fedcbafedcba': { job_id: 'fedcbafedcba', status: 'completed', result: { success: true, data: {} } },
  '/crawl': { job_id: 'abcdefabcdef', status: 'queued', url: 'https://example.com/' },
  '/crawl/abcdefabcdef': { job_id: 'abcdefabcdef', status: 'completed', results: [], has_next: false },
  '/answer': { success: true, answer: 'Yes. [1]', citations: [] },
  '/product': { success: true, url: 'https://a.com/shoe', is_product_page: true, product: { name: 'Shoe', price: 5 } },
  '/brand': { success: true, domain: 'a.com', logos: [] },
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

test('an agent job starts in the background and get_agent_job reads it', async () => {
  const { result, request } = await run(App.creates.start_agent_job, { prompt: 'goal', urls: ['https://a.com'], only_urls: true, webhook_url: 'https://b.com/hook' });
  assert.deepEqual(request, { method: 'POST', path: '/agent/jobs', body: { prompt: 'goal', urls: ['https://a.com'], only_urls: true, webhook_url: 'https://b.com/hook' } });
  const found = await run(App.searches.get_agent_job, { job_id: result.job_id });
  assert.equal(found.result[0].id, 'fedcbafedcba');
  assert.equal(found.result[0].status, 'completed');
});

test('scrape sends browser options and document pages', async () => {
  const { request } = await run(App.creates.scrape, { url: 'https://example.com', wait_for_selector: '#main', block_popups: true, profile: 'me', pages: '1-3' });
  assert.deepEqual(request.body, { url: 'https://example.com', wait_for_selector: '#main', block_popups: true, profile: 'me', document: { pages: '1-3' } });
});

test('scrape turns the chosen outputs and rules into request fields', async () => {
  const { request } = await run(App.creates.scrape, { url: 'https://example.com', outputs: ['links', 'emails'], parse_rules: '{"title":"h1"}' });
  assert.deepEqual(request.body, { url: 'https://example.com', links: true, emails: true, parse_rules: { title: 'h1' } });
});

test('answer stays within the time Zapier allows', async () => {
  const { result, request } = await run(App.creates.answer, { question: 'Is it?', include_domains: ['a.com'] });
  assert.equal(result.answer, 'Yes. [1]');
  assert.deepEqual(request.body, { question: 'Is it?', include_domains: ['a.com'], depth: 'fast', timeout: 25000 });
});

test('search returns one item per page', async () => {
  const { result, request } = await run(App.searches.web_search, { query: 'q', num_results: 1, vertical: 'news' });
  assert.equal(result[0].id, 'https://a.com/');
  assert.equal(request.body.vertical, 'news');
});

test('get_product finds nothing on a page without a product', async () => {
  const { result } = await run(App.searches.get_product, { url: 'https://a.com/shoe' });
  assert.deepEqual(result, [{ id: 'https://a.com/shoe', url: 'https://a.com/shoe', name: 'Shoe', price: 5 }]);
  const found = answers['/product'];
  answers['/product'] = { success: true, url: 'https://a.com/', is_product_page: false, product: null };
  assert.deepEqual((await run(App.searches.get_product, { url: 'https://a.com' })).result, []);
  answers['/product'] = found;
});

test('get_brand looks up a domain', async () => {
  const { result, request } = await run(App.searches.get_brand, { domain: 'a.com' });
  assert.equal(result[0].id, 'a.com');
  assert.deepEqual(request.body, { domain: 'a.com', timeout: 25000 });
});
