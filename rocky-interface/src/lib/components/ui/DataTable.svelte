<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		/** Names the table for screen readers and for the scrollable region. */
		label: string;
		/** Smallest width before the table scrolls sideways inside its own box. */
		minWidth?: string;
		/** The <thead> and <tbody>. Use the rk-table__num and rk-table__muted cell classes. */
		children: Snippet;
	};

	let { label, minWidth = '640px', children }: Props = $props();
</script>

<!-- The region is focusable so keyboard users can scroll a wide table. -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<div class="rk-table-wrap" role="region" aria-label={label} tabindex="0">
	<table class="rk-table" style:min-width={minWidth}>
		{@render children()}
	</table>
</div>
