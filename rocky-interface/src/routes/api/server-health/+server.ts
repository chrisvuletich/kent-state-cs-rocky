import { json, type RequestHandler } from '@sveltejs/kit';
import * as env from '$app/env/private';

type ServiceName = 'web' | 'backend' | 'granite' | 'chat-api' | 'ollama';

type ServiceHealth = {
	name: ServiceName;
	ok: boolean;
	latencyMs: number;
};

type ServiceDefinition = {
	name: Exclude<ServiceName, 'web'>;
	url: string;
};

type CachedHealth = {
	expiresAt: number;
	services: ServiceHealth[];
};

const HEALTH_CACHE_TTL_MS = 5_000;
let cachedHealth: CachedHealth | null = null;
let healthCheckInFlight: Promise<ServiceHealth[]> | null = null;

const SERVICES: ServiceDefinition[] = [
	{
		name: 'backend',
		url: env.ROCKY_BACKEND_HEALTH_URL?.trim() || 'http://127.0.0.1:5001/health'
	},
	{
		name: 'granite',
		url: env.ROCKY_GRANITE_HEALTH_URL?.trim() || 'http://127.0.0.1:5002/health'
	},
	{
		name: 'chat-api',
		url: env.ROCKY_CHAT_API_HEALTH_URL?.trim() || 'http://127.0.0.1:5003/health'
	},
	{
		name: 'ollama',
		url: env.ROCKY_OLLAMA_HEALTH_URL?.trim() || 'http://granite.cs.kent.edu:11434/api/tags'
	}
];

async function probeServices(): Promise<ServiceHealth[]> {
	return Promise.all(
		SERVICES.map(async (service) => {
			const startedAt = Date.now();

			try {
				// These are server-to-server probes. SvelteKit's event.fetch adds
				// the site's Origin, which Ollama rejects, even for a healthy server.
				const serviceResponse = await globalThis.fetch(service.url, {
					credentials: 'omit',
					redirect: 'error',
					signal: AbortSignal.timeout(3000)
				});
				await serviceResponse.body?.cancel();

				return {
					name: service.name,
					ok: serviceResponse.ok,
					latencyMs: Date.now() - startedAt
				};
			} catch {
				return {
					name: service.name,
					ok: false,
					latencyMs: Date.now() - startedAt
				};
			}
		})
	);
}

async function getCheckedServices(forceRefresh: boolean): Promise<ServiceHealth[]> {
	const now = Date.now();
	if (!forceRefresh && cachedHealth && cachedHealth.expiresAt > now) {
		return cachedHealth.services;
	}

	if (!healthCheckInFlight) {
		healthCheckInFlight = probeServices().then((services) => {
			cachedHealth = {
				expiresAt: Date.now() + HEALTH_CACHE_TTL_MS,
				services
			};
			return services;
		});
	}

	try {
		return await healthCheckInFlight;
	} finally {
		healthCheckInFlight = null;
	}
}

export const GET: RequestHandler = async ({ url }) => {
	const checkedServices = await getCheckedServices(url.searchParams.get('refresh') === '1');

	const services: ServiceHealth[] = [
		{
			name: 'web',
			ok: true,
			latencyMs: 0
		},
		...checkedServices
	];

	const allHealthy = services.every((service) => service.ok);

	return json(
		{
			ok: allHealthy,
			services
		},
		{
			status: allHealthy ? 200 : 503,
			headers: { 'Cache-Control': 'no-store' }
		}
	);
};
