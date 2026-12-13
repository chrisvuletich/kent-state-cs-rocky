import { afterEach, expect, it, vi } from 'vitest';
import { historyProxy } from './historyProxy';

vi.mock('./chatProxy', () => ({
	CHAT_API_BASE_URL: 'http://chat.invalid',
	requireChatUser: () => ({ id: 'student' }),
	chatRequestHeaders: () => ({ 'X-User': 'student' })
}));

afterEach(() => {
	vi.restoreAllMocks();
});

function historyRequest(fetch: typeof globalThis.fetch) {
	const url = new URL('https://example.invalid/chat?before=cursor&user_id=other');
	return { url, fetch, locals: {} as App.Locals, request: new Request(url) };
}

it('forwards only the page controls and authenticated identity, without caching history', async () => {
	const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ messages: [] }));
	const response = await historyProxy(historyRequest(fetch), 'abc');
	expect(response.headers.get('cache-control')).toContain('no-store');
	const [url, init] = fetch.mock.calls[0];
	expect(url).toBe('http://chat.invalid/conversations/abc');
	expect(init?.headers).toMatchObject({ 'X-User': 'student' });
	expect(JSON.parse(String(init?.body))).toEqual({
		page: true,
		before: 'cursor',
		attachment_id: null
	});
});

it('rejects reserved or malformed IDs before forwarding', async () => {
	const fetch = vi.fn();
	for (const id of ['list', '../list', 'a/b', '']) {
		expect((await historyProxy(historyRequest(fetch), id)).status).toBe(400);
	}
	expect(fetch).not.toHaveBeenCalled();
});

it('reports a timeout even if the upstream stalls mid-body', async () => {
	const deadline = new AbortController();
	const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal);
	const response = await historyProxy(
		historyRequest(async (_, init) => {
			const body = new ReadableStream({
				start(controller) {
					init?.signal?.addEventListener('abort', () => controller.error(new Error('timeout')));
					deadline.abort();
				}
			});
			return new Response(body);
		})
	);
	expect(timeout).toHaveBeenCalledWith(12000);
	expect(response.status).toBe(504);
	expect(await response.json()).toMatchObject({ error: expect.stringContaining('retry') });
});
