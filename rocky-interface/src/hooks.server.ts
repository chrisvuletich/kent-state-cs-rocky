import { redirect } from '@sveltejs/kit';
import type { Handle } from '@sveltejs/kit/hooks';
import { getUserByEmail, SESSION_COOKIE_NAME, SESSION_COOKIE_OPTIONS } from '$lib/server/mockAuth';
import { getDefaultUserSettings } from '$lib/settings/userSettings';
import { frameFromPathname } from '$lib/navigation/appRoute';
import { framesForRole, type FrameName } from '$lib/types/frame';
import { readSessionEmail } from '$lib/server/sessionAuth';
import { parseThemeCookie, themeCookieName } from '$lib/server/themePreferenceCookie';

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const FRAME_COOKIE_NAME = 'rocky_current_frame';

function isPathAllowedForDeactivated(pathname: string): boolean {
	if (pathname === '/deactivated' || pathname === '/logout') {
		return true;
	}

	if (pathname.startsWith('/auth/')) {
		return true;
	}

	return false;
}

// Students come to Rocky to ask questions, so a student with no remembered page
// starts in chat. Instructors and administrators start on the dashboard.
function defaultFrameForRole(role: string | undefined): FrameName {
	return role === 'student' ? 'chat' : 'dashboard';
}

function readInitialFrameFromCookie(
	rawValue: string | undefined,
	isAdmin: boolean,
	role: string | undefined
): FrameName {
	const allowedFrames = framesForRole(isAdmin);
	if (!rawValue) {
		return defaultFrameForRole(role);
	}

	const value = rawValue.trim().toLowerCase();
	if (allowedFrames.includes(value as FrameName)) {
		return value as FrameName;
	}

	return defaultFrameForRole(role);
}

// The signed-in screens: "/" and each screen's own path, such as /chat or /courses/42.
function isAppPath(pathname: string): boolean {
	return pathname === '/' || frameFromPathname(pathname) !== null;
}

function isRootActionRequest(pathname: string, method: string): boolean {
	return isAppPath(pathname) && MUTATING_METHODS.has(method.toUpperCase());
}

export const handle: Handle = async ({ event, resolve }) => {
	const sessionToken = event.cookies.get(SESSION_COOKIE_NAME);
	const sessionEmail = readSessionEmail(sessionToken);
	let currentUser = null;

	if (sessionEmail) {
		currentUser = await getUserByEmail(sessionEmail);
		if (!currentUser) {
			event.cookies.delete(SESSION_COOKIE_NAME, SESSION_COOKIE_OPTIONS);
		}
	} else if (sessionToken) {
		event.cookies.delete(SESSION_COOKIE_NAME, SESSION_COOKIE_OPTIONS);
	}

	event.locals.currentUser = currentUser;
	event.locals.themePreference = currentUser
		? (parseThemeCookie(event.cookies.get(themeCookieName(currentUser.id))) ?? 'light')
		: 'light';
	event.locals.userSettings = getDefaultUserSettings();
	event.locals.initialFrame = readInitialFrameFromCookie(
		event.cookies.get(FRAME_COOKIE_NAME),
		currentUser?.isAdmin ?? false,
		currentUser?.role
	);

	const isRootPath = isAppPath(event.url.pathname);
	const isRootAction = isRootActionRequest(event.url.pathname, event.request.method);

	if ((isRootPath || isRootAction) && !currentUser) {
		throw redirect(303, '/login');
	}

	if (!currentUser && event.url.pathname === '/deactivated') {
		throw redirect(303, '/login');
	}

	if (currentUser && !currentUser.isActive && !isPathAllowedForDeactivated(event.url.pathname)) {
		if (event.url.pathname.startsWith('/api/')) {
			return new Response(
				JSON.stringify({
					error: {
						message: 'This account is inactive.',
						type: 'permission_error',
						code: 'account_inactive'
					}
				}),
				{
					status: 403,
					headers: { 'Content-Type': 'application/json' }
				}
			);
		}
		throw redirect(303, '/deactivated');
	}

	if (currentUser && currentUser.isActive && event.url.pathname === '/deactivated') {
		throw redirect(303, '/');
	}

	if (event.url.pathname.startsWith('/login') && currentUser) {
		throw redirect(303, '/');
	}

	return resolve(event, {
		transformPageChunk: ({ html }) =>
			html.replace(
				'<html lang="en">',
				`<html lang="en" data-theme="${event.locals.themePreference}">`
			)
	});
};
