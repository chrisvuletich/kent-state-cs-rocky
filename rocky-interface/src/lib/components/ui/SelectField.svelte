<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		label: string;
		value?: string;
		help?: string;
		error?: string;
		/** The <option> elements. */
		children: Snippet;
		[attribute: string]: unknown;
	};

	let { label, value = $bindable(''), help, error, children, ...rest }: Props = $props();

	const id = $props.id();
	let describedBy = $derived(error ? `${id}-error` : help ? `${id}-help` : undefined);
</script>

<div class="rk-field">
	<label class="rk-field__label" for={id}>{label}</label>
	<select
		class="rk-field__control"
		{id}
		bind:value
		aria-invalid={error ? 'true' : undefined}
		aria-describedby={describedBy}
		{...rest}
	>
		{@render children()}
	</select>
	{#if error}
		<span class="rk-field__error" id="{id}-error">{error}</span>
	{:else if help}
		<span class="rk-field__help" id="{id}-help">{help}</span>
	{/if}
</div>
