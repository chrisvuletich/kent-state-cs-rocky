import { afterEach, expect, it, vi } from 'vitest';
import { historyPage, readHistory } from './history';

afterEach(() => {
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

it('bounds browser history requests and explains how to recover', async () => {
	const deadline = new AbortController();
	const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal);
	vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
		deadline.abort();
		init.signal?.throwIfAborted();
	});
	await expect(readHistory('/abc', new AbortController().signal)).rejects.toThrow('try again');
	expect(timeout).toHaveBeenCalledWith(15000);
});

it('does not render a response for a different conversation', async () => {
	vi.stubGlobal('fetch', async () =>
		Response.json({ conversation: { conversation_id: 'other' }, messages: [] })
	);
	await expect(historyPage('abc', null, new AbortController().signal)).rejects.toThrow(
		'conversation'
	);
});
