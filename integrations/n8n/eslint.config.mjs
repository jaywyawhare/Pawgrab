import { config } from '@n8n/node-cli/eslint';

const N8N_VERIFICATION_ONLY_RULES_OFF = {
	'n8n-nodes-base/community-package-json-license-not-default': 'off',
	'@n8n/community-nodes/valid-author': 'off',
};

export default [
	...config,
	{
		files: ['package.json'],
		rules: N8N_VERIFICATION_ONLY_RULES_OFF,
	},
];
