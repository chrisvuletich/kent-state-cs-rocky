import { redirect } from '@sveltejs/kit';
import { rootRedirectTarget } from '$lib/navigation/appRoute';
import type { PageServerLoad } from './$types';

// "/" is only an entry point: it sends people to their last or starting page,
// and turns links of the old /?frame=... form into the screen's own path.
export const load: PageServerLoad = async ({ locals, url }) => {
	if (!locals.currentUser) {
		throw redirect(303, '/login');
	}

	throw redirect(303, rootRedirectTarget(url, locals.initialFrame, locals.currentUser.isAdmin));
};
