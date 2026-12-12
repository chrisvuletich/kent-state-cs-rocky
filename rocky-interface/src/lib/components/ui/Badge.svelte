<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		tone?: 'neutral' | 'success' | 'warning' | 'danger' | 'info';
		children: Snippet;
	};

	let { tone = 'neutral', children }: Props = $props();
</script>

<span class="rk-badge rk-badge--{tone}">{@render children()}</span>
