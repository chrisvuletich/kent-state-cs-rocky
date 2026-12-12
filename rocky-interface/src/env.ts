import { defineEnvVars } from '@sveltejs/kit/env';

// Read at startup, not build time. The consumers validate required values by app mode.
const optional = { schema: (value: string | undefined) => value };
const client = { ...optional, public: true };

export const variables = defineEnvVars({
	PUBLIC_APP_ENV: client,
	PUBLIC_API_BASE_URL: client,
	PUBLIC_ENABLE_MICROSOFT_OAUTH: client,
	PUBLIC_MICROSOFT_CLIENT_ID: client,
	PUBLIC_MICROSOFT_TENANT_ID: client,
	ROCKY_SESSION_SECRET: optional,
	ROCKY_INTERNAL_PROXY_SECRET: optional,
	ROCKY_HIDDEN_API_KEY_SECRET: optional,
	ROCKY_CHAT_API_KEY: optional,
	ROCKY_CHAT_API_URL: optional,
	ROCKY_PUBLIC_MODEL: optional,
	OLLAMA_MODEL: optional,
	ROCKY_ENABLE_STREAMING: optional,
	ROCKY_BACKEND_HEALTH_URL: optional,
	ROCKY_GRANITE_HEALTH_URL: optional,
	ROCKY_CHAT_API_HEALTH_URL: optional,
	ROCKY_OLLAMA_HEALTH_URL: optional
});
