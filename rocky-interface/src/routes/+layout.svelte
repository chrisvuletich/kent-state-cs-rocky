<script lang="ts">
	import '$lib/styles/foundation/global.css';
	import FeedbackPopup from '$lib/components/FeedbackPopup.svelte';

	import { page } from '$app/state';
	let { children } = $props();
	// Signed-in screens bring their own shell and <main>; see routes/(app)/+layout.svelte.
	// An error page replaces that shell, so it needs the plain <main> below.
	let hasAppShell = $derived(!page.error && (page.route.id?.startsWith('/(app)') ?? false));
</script>

<FeedbackPopup />
{#if hasAppShell}
	{@render children?.()}
{:else}
	<main>
		{@render children?.()}
	</main>
{/if}
