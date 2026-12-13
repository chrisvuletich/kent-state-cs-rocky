import { json } from '@sveltejs/kit';
import { CHAT_API_BASE_URL, chatRequestHeaders, requireChatUser } from './chatProxy';

export async function historyProxy(
	{
		request,
		fetch,
		locals,
		url
	}: Pick<import('@sveltejs/kit').RequestEvent, 'request' | 'fetch' | 'locals' | 'url'>,
	conversationId?: string
) {
	const user = requireChatUser(locals);
	const before = url.searchParams.get('before');
	const attachment_id = url.searchParams.get('attachment');
	if (
		conversationId !== undefined &&
		(!/^[\w-]{1,128}$/.test(conversationId) || conversationId === 'list')
	) {
		return json({ error: 'Invalid conversation.' }, { status: 400 });
	}
	const timeout = AbortSignal.timeout(12000);
	try {
		const response = await fetch(`${CHAT_API_BASE_URL}/conversations/${conversationId ?? 'list'}`, {
			method: 'POST',
			signal: AbortSignal.any([request.signal, timeout]),
			headers: {
				'Content-Type': 'application/json',
				Accept: 'application/json',
				...chatRequestHeaders(user)
			},
			body: JSON.stringify(conversationId ? { page: true, before, attachment_id } : {})
		});
		return json(await response.json(), {
			status: response.status,
			headers: { 'Cache-Control': 'private, no-store' }
		});
	} catch {
		return timeout.aborted
			? json({ error: 'Chat history timed out. Please retry.' }, { status: 504 })
			: json({ error: 'Unable to load chat history.' }, { status: 502 });
	}
}
