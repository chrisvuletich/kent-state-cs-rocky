import { fileURLToPath } from 'node:url';
import adapter from '@sveltejs/adapter-node';
import { sveltekit } from '@sveltejs/kit/vite';
import { loadEnv } from 'vite';
import { defineConfig } from 'vitest/config';

export default defineConfig(({ mode, command }) => {
	const baseConfig = {
		plugins: [sveltekit({ adapter: adapter() })],
		// Rocky deploys build/ without node_modules. Chat and Help import these
		// renderers on the server, even before a user opens a message.
		// In dev, leave CommonJS loading to Node (highlight.js uses require).
		ssr: command === 'build' ? { noExternal: ['highlight.js', 'katex'] } : undefined,
		resolve: { alias: { $lib: fileURLToPath(new URL('./src/lib', import.meta.url)) } },
		optimizeDeps: {
			exclude: ['@azure/msal-browser']
		},
		test: {
			coverage: {
				provider: 'v8' as const,
				include: ['src/**/*.{ts,svelte}'],
				exclude: ['src/**/*.test.ts', 'src/**/*.spec.ts', 'src/**/*.d.ts'],
				reporter: ['text-summary', 'json-summary'],
				reportsDirectory: 'coverage',
				reportOnFailure: true,
				skipFull: true,
				thresholds: {
					statements: 14,
					branches: 16,
					functions: 13,
					lines: 15
				}
			}
		}
	};

	if (command === 'build' || mode === 'test' || mode === 'production') {
		return baseConfig;
	}

	const env = loadEnv(mode, '.', 'ROCKY_');
	const host = env.ROCKY_WEB_HOST?.trim();
	if (!host) {
		throw new Error('Missing required env var: ROCKY_WEB_HOST');
	}

	const rawPort = env.ROCKY_WEB_PORT?.trim();
	if (!rawPort) {
		throw new Error('Missing required env var: ROCKY_WEB_PORT');
	}

	const port = Number(rawPort);
	if (!Number.isInteger(port) || port < 1 || port > 65535) {
		throw new Error(
			`Invalid ROCKY_WEB_PORT: "${rawPort}". Expected an integer between 1 and 65535.`
		);
	}

	const rawAllowedHosts = env.ROCKY_ALLOWED_HOSTS?.trim();
	if (!rawAllowedHosts) {
		throw new Error('Missing required env var: ROCKY_ALLOWED_HOSTS');
	}

	const allowedHosts = rawAllowedHosts
		.split(',')
		.map((entry) => entry.trim())
		.filter((entry) => entry.length > 0);

	if (allowedHosts.length === 0) {
		throw new Error(
			'Invalid ROCKY_ALLOWED_HOSTS: provide at least one host, e.g. "localhost,127.0.0.1".'
		);
	}

	return {
		...baseConfig,
		server: {
			allowedHosts,
			host,
			port
		}
	};
});
