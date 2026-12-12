import { error, json, type RequestHandler } from '@sveltejs/kit';
import { getUserByEmail, SESSION_COOKIE_NAME, SESSION_COOKIE_OPTIONS } from '$lib/server/mockAuth';
import { ENABLE_PREVIEW_AUTH } from '$lib/config/env';
import { createSessionToken } from '$lib/server/sessionAuth';

const FRAME_COOKIE_NAME = 'rocky_current_frame';
// Preview-only login endpoint. Microsoft OAuth issues sessions through /auth/microsoft/login.
export const POST: RequestHandler = async ({ request, cookies }) => {
	if (!ENABLE_PREVIEW_AUTH) {
		throw error(404, 'Not found.');
	}

	const body = (await request.json()) as Partial<{ email: string }>;
	const email = body.email?.trim();

	if (!email) {
		throw error(400, 'Email is required.');
	}

	const user = await getUserByEmail(email);
	if (!user) {
		throw error(401, 'Invalid login user.');
	}

	cookies.set(SESSION_COOKIE_NAME, createSessionToken(user.email), SESSION_COOKIE_OPTIONS);
	// Forget the last page so the server picks this role's starting page (see hooks.server.ts).
	cookies.delete(FRAME_COOKIE_NAME, { path: '/' });
	return json({ ok: true, user });
};
