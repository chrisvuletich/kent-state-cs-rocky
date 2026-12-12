import { redirect } from '@sveltejs/kit';
import { appPath, frameFromRouteId } from '$lib/navigation/appRoute';
import { getSettingsForUser } from '$lib/server/userSettingsStore';
import { THEME_COOKIE_OPTIONS, themeCookieName } from '$lib/server/themePreferenceCookie';
import { canAccessFrame } from '$lib/types/frame';
import type { LayoutServerLoad } from './$types';

// This reads the route, not the full address, so it runs again when the screen
// changes but not for a move between courses, course tabs or conversations.
export const load: LayoutServerLoad = async ({ cookies, locals, route }) => {
	if (!locals.currentUser) {
		throw redirect(303, '/login');
	}

	const frame = frameFromRouteId(route.id) ?? 'dashboard';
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

	return {
		currentUser: locals.currentUser,
		themePreference: locals.themePreference,
		userSettings: locals.userSettings,
		initialFrame: frame
	};
};
