import { afterEach, describe, expect, it, vi } from 'vitest';
import { getDefaultUserSettings } from '$lib/settings/userSettings';
import { themeCookieName } from '$lib/server/themePreferenceCookie';
import type { User } from '$lib/types/user';
import { load } from './+layout.server';

const ACTIVE_USER: User = {
	id: 'admin-1',
	firstName: 'Offline',
	lastName: 'Admin',
	displayName: 'Offline Admin',
	email: 'admin.local@kent.edu',
	apiKeyOwnerId: 'admin-1',
	isAdmin: true,
	role: 'admin',
	isActive: true
};

function layoutEvent(user: User | null = ACTIVE_USER) {
	return {
		cookies: {
			set: vi.fn()
		},
		locals: {
			currentUser: user,
			themePreference: 'light',
			userSettings: getDefaultUserSettings(),
			initialFrame: 'dashboard'
		},
		url: new URL('http://rocky.example.invalid/?frame=dashboard')
	};
}

describe('root layout', () => {
	afterEach(() => vi.unstubAllGlobals());

	it('does not load appearance settings for a non-app page', async () => {
		const backendFetch = vi.fn();
		vi.stubGlobal('fetch', backendFetch);
		const event = layoutEvent();
		event.url = new URL('http://rocky.example.invalid/credits');

		const data = await load(event as never);

		expect(backendFetch).not.toHaveBeenCalled();
		expect(event.cookies.set).not.toHaveBeenCalled();
		expect(data).toMatchObject({
			currentUser: ACTIVE_USER,
			themePreference: 'light',
			userSettings: getDefaultUserSettings()
		});
	});
});
