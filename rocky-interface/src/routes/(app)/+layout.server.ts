import { redirect } from '@sveltejs/kit';
import { appPath, frameFromPathname } from '$lib/navigation/appRoute';
import { getSettingsForUser } from '$lib/server/userSettingsStore';
import { THEME_COOKIE_OPTIONS, themeCookieName } from '$lib/server/themePreferenceCookie';
import { canAccessFrame } from '$lib/types/frame';
import type { LayoutServerLoad } from './$types';

const FRAME_COOKIE_NAME = 'rocky_current_frame';
const FRAME_COOKIE_MAX_AGE_SECONDS = 60 * 60;

export const load: LayoutServerLoad = async ({ cookies, locals, url }) => {
	if (!locals.currentUser) {
		throw redirect(303, '/login');
	}

	const frame = frameFromPathname(url.pathname) ?? 'dashboard';
	if (!canAccessFrame(frame, locals.currentUser.isAdmin)) {
		throw redirect(303, appPath('dashboard'));
	}

	if (locals.currentUser.isActive) {
		const settings = await getSettingsForUser(locals.currentUser);
		locals.themePreference = settings.themePreference;
		locals.userSettings = settings;
		cookies.set(
			themeCookieName(locals.currentUser.id),
			settings.themePreference,
			THEME_COOKIE_OPTIONS
		);
	}

	// Remembered so that opening "/" returns to the page the person was last on.
	cookies.set(FRAME_COOKIE_NAME, frame, {
		path: '/',
		maxAge: FRAME_COOKIE_MAX_AGE_SECONDS,
		sameSite: 'lax'
	});

	return {
		currentUser: locals.currentUser,
		themePreference: locals.themePreference,
		userSettings: locals.userSettings,
		initialFrame: frame
	};
};
