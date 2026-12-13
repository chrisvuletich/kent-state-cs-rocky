import type { RequestHandler } from '@sveltejs/kit';
import { historyProxy } from '$lib/server/historyProxy';

export const POST: RequestHandler = (event) => historyProxy(event, event.params.conversation_id);
