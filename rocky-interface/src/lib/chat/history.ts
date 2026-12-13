import type { ChatMessage } from '$lib/types/chat';
import { storedChatImages } from './imageAttachments';

export async function readHistory(path: string, signal?: AbortSignal) {
	const timeout = AbortSignal.timeout(15000);
	try {
		const response = await fetch('/api/chat/conversations' + path, {
			method: 'POST',
			signal: signal ? AbortSignal.any([timeout, signal]) : timeout
		});
		const data = await response.json().catch(() => null);
		if (!response.ok) {
			const message = typeof data?.error === 'string' ? data.error : data?.error?.message;
			throw new Error(
				typeof message === 'string' && message
					? message
					: 'Chat history is temporarily unavailable.'
			);
		}
		if (!data) throw new Error('Unable to read chat history.');
		return data;
	} catch (error) {
		if (timeout.aborted) throw new Error('Chat history took too long to load. Please try again.');
		if (error instanceof TypeError)
			throw new Error('Could not reach chat history. Please try again.');
		throw error;
	}
}

export async function historyPage(id: string, before: string | null, signal: AbortSignal) {
	const path =
		'/' + encodeURIComponent(id) + (before ? '?before=' + encodeURIComponent(before) : '');
	const data = await readHistory(path, signal);
	if (
		!Array.isArray(data?.messages) ||
		(data.conversation && data.conversation.conversation_id !== id)
	) {
		throw new Error('Unable to read this conversation.');
	}
	const messages: ChatMessage[] = [];
	for (const row of data.messages) {
		if ((row?.role !== 'user' && row?.role !== 'assistant') || typeof row.content !== 'string') {
			throw new Error('Unable to read this message.');
		}
		const messageId = row.message_id || crypto.randomUUID();
		messages.push({
			id: messageId,
			role: row.role,
			content: row.content,
			createdAt: row.created_at,
			state: row.status && row.status !== 'sent' ? 'failed' : 'sent',
			persisted: true,
			images: storedChatImages(row.input_images, messageId),
			attachmentId: row.attachment_id,
			imageCount: row.image_count
		});
	}
	return { messages, before: typeof data.before === 'string' ? data.before : null };
}

export async function historyImages(
	conversation: string,
	message: ChatMessage,
	signal: AbortSignal
) {
	const path =
		'/' +
		encodeURIComponent(conversation) +
		'?attachment=' +
		encodeURIComponent(message.attachmentId || '');
	const data = await readHistory(path, signal);
	const images = storedChatImages(data?.input_images, message.id);
	if (!images.length || images.length !== message.imageCount) {
		throw new Error('Could not load all attached images. Try again.');
	}
	return images;
}
