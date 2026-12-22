import type {
	IAuthenticateGeneric,
	ICredentialTestRequest,
	ICredentialType,
	INodeProperties,
} from 'n8n-workflow';

const KEY_PROTECTED_PATH = '/health/capabilities';

export class PawgrabApi implements ICredentialType {
	name = 'pawgrabApi';

	displayName = 'Pawgrab API';

	icon = 'file:../nodes/Pawgrab/pawgrab.svg' as const;

	documentationUrl =
		'https://github.com/jaywyawhare/Pawgrab/tree/master/integrations/n8n#credentials';

	properties: INodeProperties[] = [
		{
			displayName: 'Base URL',
			name: 'baseUrl',
			type: 'string',
			default: 'http://localhost:8000',
			required: true,
			description: 'Address of your Pawgrab server, as n8n reaches it',
		},
		{
			displayName: 'API Key',
			name: 'apiKey',
			type: 'string',
			typeOptions: { password: true },
			default: '',
			description: 'The PAWGRAB_API_KEY of the server. Leave empty if it has none.',
		},
	];

	authenticate: IAuthenticateGeneric = {
		type: 'generic',
		properties: {
			headers: {
				Authorization: '=Bearer {{$credentials.apiKey}}',
			},
		},
	};

	test: ICredentialTestRequest = {
		request: {
			baseURL: '={{$credentials.baseUrl.replace(/\\/+$/, "")}}',
			url: KEY_PROTECTED_PATH,
		},
	};
}
