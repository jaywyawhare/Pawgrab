'use strict';

/** The server address without a trailing slash. */
const baseUrl = (bundle) => bundle.authData.base_url.replace(/\/+$/, '');

module.exports = { baseUrl };
