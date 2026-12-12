<script lang="ts">
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		lines?: number;
		/** What is loading, read out by screen readers. */
		label?: string;
	};

	let { lines = 3, label = 'Loading' }: Props = $props();

	const widths = ['60%', '90%', '75%', '85%', '50%'];
</script>

<div class="rk-skeleton" role="status" aria-label={label}>
	{#each Array.from({ length: lines }, (_, index) => index) as index (index)}
		<div class="rk-skeleton__line" style:width={widths[index % widths.length]}></div>
	{/each}
</div>
