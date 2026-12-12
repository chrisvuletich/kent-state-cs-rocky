import type { LayoutServerLoad } from './$types';

// Signed-in screens add their own data in routes/(app)/+layout.server.ts.
export const load: LayoutServerLoad = async ({ locals }) => {
	return {
		currentUser: locals.currentUser,
		themePreference: locals.themePreference,
		userSettings: locals.userSettings,
		initialFrame: locals.initialFrame
	};
};
