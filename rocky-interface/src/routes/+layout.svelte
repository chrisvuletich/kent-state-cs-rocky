<script lang="ts">
	import '$lib/styles/foundation/global.css';
	import FeedbackPopup from '$lib/components/FeedbackPopup.svelte';

	import { page } from '$app/state';
	let { children } = $props();
	// Signed-in screens bring their own shell and <main>; see routes/(app)/+layout.svelte.
	let hasAppShell = $derived(page.route.id?.startsWith('/(app)') ?? false);
</script>

<FeedbackPopup />
{#if hasAppShell}
	{@render children?.()}
{:else}
	<main>
		{@render children?.()}
	</main>
{/if}
