import { browser } from '$app/env';
import { updateCurrentUserSetting } from '$lib/api/userSettings';
import { writable } from 'svelte/store';
import { type ThemePreference } from '$lib/settings/userSettings';

// The theme now showing. Every theme control reads this, so they cannot disagree.
// It is only written in the browser, so nothing is shared between server requests.
export const activeTheme = writable<ThemePreference | null>(null);

export function applyThemePreference(preference: ThemePreference): void {
	if (!browser) {
		return;
	}

	document.documentElement.setAttribute('data-theme', preference);
	// Native controls and scrollbars follow this, not the attribute.
	document.documentElement.style.colorScheme = preference;
	activeTheme.set(preference);
}

export async function setThemePreference(preference: ThemePreference): Promise<void> {
	if (!browser) {
		return;
	}

	applyThemePreference(preference);
	await updateCurrentUserSetting('themePreference', preference);
}
