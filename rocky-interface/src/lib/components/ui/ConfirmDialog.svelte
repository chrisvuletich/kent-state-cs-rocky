<script lang="ts">
	import type { Snippet } from 'svelte';
	import Button from './Button.svelte';
	import Dialog from './Dialog.svelte';

	type Props = {
		open?: boolean;
		/** Ask the question plainly, for example "Remove Mila Ross from CS 2410?". */
		title: string;
		/** Say what will happen and what will not. */
		children?: Snippet;
		confirmLabel: string;
		cancelLabel?: string;
		/** Use for actions that delete or revoke something. */
		destructive?: boolean;
		busy?: boolean;
		onconfirm: () => void;
	};

	let {
		open = $bindable(false),
		title,
		children,
		confirmLabel,
		cancelLabel = 'Cancel',
		destructive = false,
		busy = false,
		onconfirm
	}: Props = $props();
</script>

<Dialog bind:open {title} {children}>
	{#snippet actions()}
		<Button onclick={() => (open = false)}>{cancelLabel}</Button>
		<Button variant={destructive ? 'danger' : 'primary'} {busy} onclick={onconfirm}>
			{confirmLabel}
		</Button>
	{/snippet}
</Dialog>
