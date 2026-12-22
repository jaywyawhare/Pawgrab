'use strict';

const { baseUrl } = require('./base-url');

const KEY_PROTECTED_PATH = '/health/capabilities';

module.exports = {
  type: 'custom',
  fields: [
    {
      key: 'base_url',
      label: 'Server URL',
      required: true,
      helpText: 'Address of your Pawgrab server. Zapier must be able to reach it over the internet.',
      placeholder: 'https://pawgrab.example.com',
    },
    {
      key: 'api_key',
      label: 'API Key',
      type: 'password',
      required: true,
      helpText: 'The PAWGRAB_API_KEY set on the server.',
    },
  ],
  test: async (z, bundle) => (await z.request(`${baseUrl(bundle)}${KEY_PROTECTED_PATH}`)).data,
  connectionLabel: '{{base_url}}',
};
