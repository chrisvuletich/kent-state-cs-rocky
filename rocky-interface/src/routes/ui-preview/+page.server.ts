import { dev } from '$app/env';
import { error } from '@sveltejs/kit';
import type { PageServerLoad } from './$types';

// Developer reference for the shared components. It is not part of the product,
// so a production build answers 404.
export const load: PageServerLoad = () => {
	if (!dev) throw error(404, 'Not found');
	return {};
};
