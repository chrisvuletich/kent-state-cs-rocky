<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		title: string;
		description?: string;
		/** The one action that fixes the empty state, if there is one. */
		children?: Snippet;
	};

	let { title, description, children }: Props = $props();
</script>

<div class="rk-empty">
	<div class="rk-empty__title">{title}</div>
	{#if description}
		<div class="rk-empty__description">{description}</div>
	{/if}
	{#if children}
		<div class="rk-empty__actions">{@render children()}</div>
	{/if}
</div>
