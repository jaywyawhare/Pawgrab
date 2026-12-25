'use strict';

const { baseUrl } = require('./base-url');

const post = async (z, bundle, path, body) => {
  const filledIn = Object.fromEntries(Object.entries(body).filter(([, value]) => ![undefined, null, ''].includes(value)));
  const response = await z.request({ url: `${baseUrl(bundle)}${path}`, method: 'POST', body: filledIn });
  return response.data;
};

/** The state of a job as the one result of a search. */
const readJob = async (z, bundle, path, params) => {
  const { data } = await z.request({ url: `${baseUrl(bundle)}${path}/${encodeURIComponent(bundle.inputData.job_id)}`, params });
  return [{ id: data.job_id, ...data }];
};

const SITE_TIMEOUT = 25000;

const urlField = { key: 'url', label: 'URL', type: 'string', required: true };
const formatsField = {
  key: 'formats',
  label: 'Formats',
  type: 'string',
  list: true,
  default: 'markdown',
  choices: ['markdown', 'html', 'text', 'json', 'csv', 'xml'],
};

const jobField = { key: 'job_id', label: 'Job ID', type: 'string', required: true };
const webhookField = (ended) => ({
  key: 'webhook_url',
  label: 'Webhook URL',
  type: 'string',
  helpText: `Called when the ${ended} ends, for example a "Webhooks by Zapier" Catch Hook of a second Zap.`,
});
const domainsField = { key: 'include_domains', label: 'Only These Domains', type: 'string', list: true, helpText: 'For example `example.com`.' };

const parseJson = (z, label, text) => {
  if (!text) return undefined;
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new z.errors.Error(`${label} is not valid JSON: ${error.message}`, 'InvalidData', 400);
  }
};

const agentFields = [
  { key: 'prompt', label: 'Goal', type: 'text', required: true },
  { key: 'urls', label: 'URLs', type: 'string', list: true, helpText: 'Pages to start from. Without them the agent searches the web.' },
  { key: 'only_urls', label: 'Only These URLs', type: 'boolean', helpText: 'Reads the given pages and nothing else.' },
  { key: 'schema', label: 'JSON Schema', type: 'text', helpText: 'JSON Schema that the result must match.' },
  { key: 'effort', label: 'Effort', type: 'string', choices: ['low', 'medium', 'high'] },
];

const agentBody = (z, { prompt, urls, only_urls, schema, effort }) => ({ prompt, urls, only_urls, schema: parseJson(z, 'JSON Schema', schema), effort });

const page = {
  id: 'https://example.com/',
  success: true,
  url: 'https://example.com/',
  markdown: '# Example Domain',
  metadata: { title: 'Example Domain', url: 'https://example.com/', status_code: 200, word_count: 28 },
};

const scrape = {
  key: 'scrape',
  noun: 'Page',
  display: { label: 'Scrape URL', description: 'Gets the content of one page, PDF or Office document as Markdown, HTML, text or data.' },
  operation: {
    inputFields: [
      urlField,
      formatsField,
      { key: 'css_selector', label: 'CSS Selector', type: 'string', helpText: 'Only extract the matching elements.' },
      {
        key: 'wait_for_js',
        label: 'Use Browser',
        type: 'boolean',
        helpText: 'Renders the page in a browser. Pawgrab decides by itself when this is empty.',
      },
      {
        key: 'wait_for_selector',
        label: 'Wait For',
        type: 'string',
        helpText: 'CSS selector of an element that must be visible before the page is read. Uses the browser.',
      },
      { key: 'block_popups', label: 'Close Popups', type: 'boolean', helpText: 'Declines cookie banners and closes popups. Uses the browser.' },
      { key: 'profile', label: 'Browser Profile', type: 'string', helpText: 'Name of a login saved on the server.' },
      { key: 'pages', label: 'Document Pages', type: 'string', helpText: 'When the URL is a file, the pages to read, for example `1-5,8`.' },
      {
        key: 'outputs',
        label: 'Also Return',
        type: 'string',
        list: true,
        choices: { links: 'Links', images: 'Images', emails: 'Email addresses', phone_numbers: 'Phone numbers', page_metadata: 'Page metadata' },
      },
      {
        key: 'parse_rules',
        label: 'Parse Rules',
        type: 'text',
        helpText: 'Fields to read with CSS selectors, as JSON, for example `{"title": "h1", "next": "a.next@href"}`. Returned in Parsed.',
      },
    ],
    perform: (z, bundle) => {
      const { outputs, parse_rules, pages, ...fields } = bundle.inputData;
      const chosen = Object.fromEntries((outputs || []).map((name) => [name, true]));
      const rules = parseJson(z, 'Parse Rules', parse_rules);
      return post(z, bundle, '/scrape', { ...fields, ...chosen, parse_rules: rules, document: pages ? { pages } : undefined });
    },
    sample: page,
  },
};

const agent = {
  key: 'agent',
  noun: 'Agent Run',
  display: {
    label: 'Run Agent',
    description: 'Extracts structured data for a goal in plain language. The server needs a language model.',
  },
  operation: {
    inputFields: agentFields,
    perform: (z, bundle) => post(z, bundle, '/agent', agentBody(z, bundle.inputData)),
    sample: { success: true, data: { heading: 'Example Domain' }, sources: ['https://example.com/'], total_tokens: 850 },
  },
};

const agentJob = { job_id: 'a1b2c3d4e5f6', status: 'queued', prompt: 'Find the heading' };

const startAgentJob = {
  key: 'start_agent_job',
  noun: 'Agent Job',
  display: {
    label: 'Start Agent Job',
    description: 'Starts an agent run in the background and returns a job ID. The server needs a language model.',
  },
  operation: {
    inputFields: [
      ...agentFields,
      webhookField('run'),
    ],
    perform: (z, bundle) => post(z, bundle, '/agent/jobs', { ...agentBody(z, bundle.inputData), webhook_url: bundle.inputData.webhook_url }),
    sample: agentJob,
  },
};

const getAgentJob = {
  key: 'get_agent_job',
  noun: 'Agent Job',
  display: { label: 'Get Agent Job', description: 'Gets the status of an agent job and, once it has ended, its result.' },
  operation: {
    inputFields: [jobField],
    perform: (z, bundle) => readJob(z, bundle, '/agent/jobs'),
    sample: { id: agentJob.job_id, ...agentJob, status: 'completed', result: { success: true, data: { heading: 'Example Domain' }, sources: ['https://example.com/'] } },
  },
};

const answer = {
  key: 'answer',
  noun: 'Answer',
  display: {
    label: 'Answer Question',
    description: 'Answers a question from web pages, with citations. The server needs a language model.',
  },
  operation: {
    inputFields: [
      { key: 'question', label: 'Question', type: 'text', required: true },
      domainsField,
      { key: 'schema', label: 'JSON Schema', type: 'text', helpText: 'JSON Schema for a structured answer in Data.' },
    ],
    perform: (z, bundle) => {
      const { question, include_domains, schema } = bundle.inputData;
      const body = { question, include_domains, schema: parseJson(z, 'JSON Schema', schema), depth: 'fast', timeout: SITE_TIMEOUT };
      return post(z, bundle, '/answer', body);
    },
    sample: {
      success: true,
      question: 'What is example.com for?',
      answer: 'It is for use in documentation examples. [1]',
      citations: [{ number: 1, url: 'https://example.com/', passage: 'This domain is for use in documentation examples.' }],
      partial: false,
    },
  },
};

const startCrawl = {
  key: 'start_crawl',
  noun: 'Crawl',
  display: { label: 'Start Crawl', description: 'Starts crawling a site and returns a job ID.' },
  operation: {
    inputFields: [
      urlField,
      { key: 'max_pages', label: 'Max Pages', type: 'integer', default: '10' },
      { key: 'max_depth', label: 'Max Depth', type: 'integer', default: '3' },
      formatsField,
      {
        key: 'sitemap',
        label: 'Sitemap',
        type: 'string',
        choices: { include: 'Crawl its pages too', skip: 'Never read it', only: 'Crawl only its pages' },
        helpText: 'When empty, it is read if the start page has no links.',
      },
      webhookField('crawl'),
    ],
    perform: (z, bundle) => post(z, bundle, '/crawl', bundle.inputData),
    sample: { job_id: 'a1b2c3d4e5f6', status: 'queued', url: 'https://example.com/' },
  },
};

const getCrawl = {
  key: 'get_crawl',
  noun: 'Crawl',
  display: { label: 'Get Crawl', description: 'Gets the status and results of a crawl.' },
  operation: {
    inputFields: [
      jobField,
      { key: 'page', label: 'Page', type: 'integer', default: '1', helpText: '50 results per page.' },
    ],
    perform: (z, bundle) => readJob(z, bundle, '/crawl', { page: bundle.inputData.page || 1 }),
    sample: { id: 'a1b2c3d4e5f6', job_id: 'a1b2c3d4e5f6', status: 'completed', pages_scraped: 1, results: [page], has_next: false },
  },
};

const webSearch = {
  key: 'web_search',
  noun: 'Page',
  display: { label: 'Search the Web', description: 'Searches the web and scrapes the results.' },
  operation: {
    inputFields: [
      { key: 'query', label: 'Query', type: 'string', required: true },
      { key: 'num_results', label: 'Number of Results', type: 'integer', default: '5', helpText: '1 to 10.' },
      {
        key: 'vertical',
        label: 'Search In',
        type: 'string',
        choices: { web: 'Web', news: 'News', papers: 'Research papers', developer: 'Developer sources', government: 'Government sites' },
      },
      domainsField,
      formatsField,
    ],
    perform: async (z, bundle) => {
      const { query, num_results, vertical, include_domains, formats } = bundle.inputData;
      const { results } = await post(z, bundle, '/search', { query, num_results, vertical, include_domains, formats });
      return results.map((result) => ({ id: result.url, ...result }));
    },
    sample: page,
  },
};

const getProduct = {
  key: 'get_product',
  noun: 'Product',
  display: { label: 'Get Product', description: 'Gets the name, price, stock and variants from a product page.' },
  operation: {
    inputFields: [urlField],
    perform: async (z, bundle) => {
      const { url, product } = await post(z, bundle, '/product', { url: bundle.inputData.url, timeout: SITE_TIMEOUT });
      return product ? [{ id: url, url, ...product }] : [];
    },
    sample: { id: 'https://example.com/shoe', url: 'https://example.com/shoe', name: 'Shoe', price: 89.9, currency: 'EUR', availability: 'in_stock' },
  },
};

const getBrand = {
  key: 'get_brand',
  noun: 'Brand',
  display: { label: 'Get Brand', description: 'Gets the name, logos, colors, social profiles and contacts of a company from its website.' },
  operation: {
    inputFields: [{ key: 'domain', label: 'Domain', type: 'string', required: true, helpText: 'For example `example.com`.' }],
    perform: async (z, bundle) => {
      const brand = await post(z, bundle, '/brand', { domain: bundle.inputData.domain, timeout: SITE_TIMEOUT });
      return [{ id: brand.domain, ...brand }];
    },
    sample: {
      id: 'example.com',
      domain: 'example.com',
      name: { value: 'Example', source: 'title', confidence: 0.6 },
      logos: [{ url: 'https://example.com/logo.svg', type: 'logo', format: 'svg' }],
      colors: [{ hex: '#336699', role: 'primary' }],
    },
  },
};

const byKey = (...actions) => Object.fromEntries(actions.map((action) => [action.key, action]));

module.exports = {
  creates: byKey(scrape, agent, startAgentJob, answer, startCrawl),
  searches: byKey(getCrawl, getAgentJob, webSearch, getProduct, getBrand),
};
