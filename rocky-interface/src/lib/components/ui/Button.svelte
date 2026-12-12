<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		variant?: 'primary' | 'secondary' | 'quiet' | 'danger' | 'danger-quiet';
		size?: 'sm' | 'md' | 'lg';
		/** Renders a real link, so navigation keeps working with reload and new tabs. */
		href?: string;
		/** Shows a spinner and blocks repeat clicks while a request is running. */
		busy?: boolean;
		disabled?: boolean;
		type?: 'button' | 'submit' | 'reset';
		children: Snippet;
		[attribute: string]: unknown;
	};

	let {
		variant = 'secondary',
		size = 'md',
		href,
		busy = false,
		disabled = false,
		type = 'button',
		children,
		...rest
	}: Props = $props();

	let classes = $derived(`rk-button rk-button--${variant} rk-button--${size}`);
</script>

{#if href && !disabled}
	<a class={classes} {href} {...rest}>{@render children()}</a>
{:else}
	<button class={classes} {type} disabled={disabled || busy} aria-busy={busy} {...rest}>
		{#if busy}<span class="rk-button__spinner" aria-hidden="true"></span>{/if}
		{@render children()}
	</button>
{/if}
