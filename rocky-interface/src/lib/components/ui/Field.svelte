<script lang="ts">
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		label: string;
		value?: string;
		type?: string;
		/** Extra guidance shown under the field. */
		help?: string;
		/** When set, the field is marked invalid and this message replaces the help text. */
		error?: string;
		[attribute: string]: unknown;
	};

	let { label, value = $bindable(''), type = 'text', help, error, ...rest }: Props = $props();

	const id = $props.id();
	let describedBy = $derived(error ? `${id}-error` : help ? `${id}-help` : undefined);
</script>

<div class="rk-field">
	<label class="rk-field__label" for={id}>{label}</label>
	<input
		class="rk-field__control"
		{id}
		{type}
		bind:value
		aria-invalid={error ? 'true' : undefined}
		aria-describedby={describedBy}
		{...rest}
	/>
	{#if error}
		<span class="rk-field__error" id="{id}-error">{error}</span>
	{:else if help}
		<span class="rk-field__help" id="{id}-help">{help}</span>
	{/if}
</div>
