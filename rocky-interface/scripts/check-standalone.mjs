// Exercise SSR exactly as deployed, away from the checkout's node_modules.
// Request only local fixture data and use the test-only login, never real accounts.
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { cp, mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

async function start(server) {
	await new Promise((resolve, reject) =>
		server.once('error', reject).listen(0, '127.0.0.1', resolve)
	);
	return 'http://127.0.0.1:' + server.address().port;
}

const student = { id: 'standalone', email: 'standalone@example.invalid', role: 'student' };
const backend = createServer((req, res) => {
	res.setHeader('Content-Type', 'application/json');
	if (req.url.startsWith('/auth/session-user?')) return res.end(JSON.stringify(student));
	if (req.url.startsWith('/user-settings?')) return res.end('{"settings":{}}');
	res.writeHead(404).end();
});

const root = await mkdtemp(join(tmpdir(), 'rocky-standalone-'));
let site;
try {
	const source = process.argv[2] || '.';
	for (const name of ['build', 'package.json']) {
		await cp(join(source, name), join(root, name), { recursive: true });
	}
	Object.assign(process.env, {
		PUBLIC_APP_ENV: 'testing',
		PUBLIC_ENABLE_MICROSOFT_OAUTH: 'false',
		PUBLIC_API_BASE_URL: await start(backend),
		ROCKY_SESSION_SECRET: randomBytes(32).toString('hex'),
		ROCKY_INTERNAL_PROXY_SECRET: randomBytes(32).toString('hex'),
		ROCKY_HIDDEN_API_KEY_SECRET: randomBytes(32).toString('hex')
	});
	delete process.env.ORIGIN;
	const { handler } = await import(pathToFileURL(join(root, 'build/handler.js')));
	site = createServer(handler);
	const origin = await start(site);
	const login = await fetch(origin + '/auth/login', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json', Origin: origin },
		body: JSON.stringify({ email: student.email }),
		redirect: 'manual'
	});
	assert.equal(login.status, 200, 'preview login');
	const cookie = login.headers.getSetCookie().find((value) => value.startsWith('rocky_session='));
	assert.ok(cookie, 'session cookie');
	for (const path of ['/chat', '/chat?conversation=sample', '/help', '/dashboard']) {
		const response = await fetch(origin + path, {
			headers: { cookie: cookie.split(';')[0] },
			redirect: 'manual'
		});
		assert.equal(response.status, 200, path);
		assert.match(await response.text(), /id="main-content"/, path);
		console.log('PASS: standalone student page', path);
	}
} finally {
	site?.close();
	backend.close();
	await rm(root, { recursive: true, force: true });
}
