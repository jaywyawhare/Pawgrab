'use strict';

const { version: platformVersion } = require('zapier-platform-core');

const { version } = require('./package.json');
const authentication = require('./authentication');
const actions = require('./actions');

const addApiKey = (request, z, bundle) => {
  if (bundle.authData.api_key) request.headers.Authorization = `Bearer ${bundle.authData.api_key}`;
  return request;
};

const explainErrors = (response, z) => {
  if (response.status < 400) return response;
  const body = response.json || {};
  const message = [body.error || `Pawgrab answered ${response.status}`, body.details].filter(Boolean).join(': ');
  if (response.status === 401) throw new z.errors.ExpiredAuthError(message);
  if (response.status === 429) {
    throw new z.errors.ThrottledError(message, Number(response.getHeader('retry-after')) || 60);
  }
  throw new z.errors.Error(message, body.code || 'PawgrabError', response.status);
};

module.exports = {
  version,
  platformVersion,
  authentication,
  beforeRequest: [addApiKey],
  afterResponse: [explainErrors],
  creates: actions.creates,
  searches: actions.searches,
};
