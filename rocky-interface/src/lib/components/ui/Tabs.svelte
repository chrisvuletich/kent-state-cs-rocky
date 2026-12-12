<script lang="ts">
	import '$lib/styles/components/modules/ui.css';

	type Tab = { label: string; href: string; current?: boolean };
	type Props = {
		/** Names the group for screen readers, for example "Course sections". */
		label: string;
		tabs: Tab[];
	};

	let { label, tabs }: Props = $props();
</script>

<nav class="rk-tabs" aria-label={label}>
	{#each tabs as tab (tab.href)}
		<a class="rk-tabs__link" href={tab.href} aria-current={tab.current ? 'page' : undefined}>
			{tab.label}
		</a>
	{/each}
</nav>
