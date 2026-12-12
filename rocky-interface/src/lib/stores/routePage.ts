import { page } from '$app/state';
import { toStore } from 'svelte/store';

// Components still using $: need a store. Create it per component, never across SSR requests.
export function routePage() {
	return toStore(() => ({ data: page.data, url: page.url }));
}
