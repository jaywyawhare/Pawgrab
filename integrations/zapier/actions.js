'use strict';

const { baseUrl } = require('./base-url');

const post = async (z, bundle, path, body) => {
  const filledIn = Object.fromEntries(Object.entries(body).filter(([, value]) => ![undefined, null, ''].includes(value)));
  const response = await z.request({ url: `${baseUrl(bundle)}${path}`, method: 'POST', body: filledIn });
  return response.data;
};

const urlField = { key: 'url', label: 'URL', type: 'string', required: true };
const formatsField = {
  key: 'formats',
  label: 'Formats',
  type: 'string',
  list: true,
  default: 'markdown',
  choices: ['markdown', 'html', 'text', 'json', 'csv', 'xml'],
};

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
  display: { label: 'Scrape URL', description: 'Gets the content of one page as Markdown, HTML, text or data.' },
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
    ],
    perform: (z, bundle) => {
      const { url, formats, css_selector, wait_for_js } = bundle.inputData;
      return post(z, bundle, '/scrape', { url, formats, css_selector, wait_for_js });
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
    inputFields: [
      { key: 'prompt', label: 'Goal', type: 'text', required: true },
      { key: 'urls', label: 'URLs', type: 'string', list: true, helpText: 'Pages to start from. Without them the agent searches the web.' },
      { key: 'schema', label: 'JSON Schema', type: 'text', helpText: 'JSON Schema that the result must match.' },
      { key: 'effort', label: 'Effort', type: 'string', choices: ['low', 'medium', 'high'] },
    ],
    perform: (z, bundle) => {
      const { prompt, urls, effort } = bundle.inputData;
      let { schema } = bundle.inputData;
      if (schema) {
        try {
          schema = JSON.parse(schema);
        } catch (error) {
          throw new z.errors.Error(`JSON Schema is not valid JSON: ${error.message}`, 'InvalidData', 400);
        }
      }
      return post(z, bundle, '/agent', { prompt, urls, schema, effort });
    },
    sample: { success: true, data: { heading: 'Example Domain' }, sources: ['https://example.com/'], total_tokens: 850 },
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
        key: 'webhook_url',
        label: 'Webhook URL',
        type: 'string',
        helpText: 'Called when the crawl ends, for example a "Webhooks by Zapier" Catch Hook of a second Zap.',
      },
    ],
    perform: (z, bundle) => {
      const { url, max_pages, max_depth, formats, webhook_url } = bundle.inputData;
      return post(z, bundle, '/crawl', { url, max_pages, max_depth, formats, webhook_url });
    },
    sample: { job_id: 'a1b2c3d4e5f6', status: 'queued', url: 'https://example.com/' },
  },
};

const getCrawl = {
  key: 'get_crawl',
  noun: 'Crawl',
  display: { label: 'Get Crawl', description: 'Gets the status and results of a crawl.' },
  operation: {
    inputFields: [
      { key: 'job_id', label: 'Job ID', type: 'string', required: true },
      { key: 'page', label: 'Page', type: 'integer', default: '1', helpText: '50 results per page.' },
    ],
    perform: async (z, bundle) => {
      const { job_id, page: number } = bundle.inputData;
      const response = await z.request({
        url: `${baseUrl(bundle)}/crawl/${encodeURIComponent(job_id)}`,
        params: { page: number || 1 },
      });
      return [{ id: response.data.job_id, ...response.data }];
    },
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
      formatsField,
    ],
    perform: async (z, bundle) => {
      const { query, num_results, formats } = bundle.inputData;
      const { results } = await post(z, bundle, '/search', { query, num_results, formats });
      return results.map((result) => ({ id: result.url, ...result }));
    },
    sample: page,
  },
};

module.exports = {
  creates: { [scrape.key]: scrape, [agent.key]: agent, [startCrawl.key]: startCrawl },
  searches: { [getCrawl.key]: getCrawl, [webSearch.key]: webSearch },
};
