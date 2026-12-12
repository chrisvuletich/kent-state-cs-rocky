<script lang="ts">
	import type { Snippet } from 'svelte';
	import '$lib/styles/components/modules/ui.css';

	type Props = {
		open?: boolean;
		title: string;
		children?: Snippet;
		/** Buttons shown at the bottom right. Put the safe choice first. */
		actions?: Snippet;
		onclose?: () => void;
	};

	let { open = $bindable(false), title, children, actions, onclose }: Props = $props();

	const id = $props.id();
	let element: HTMLDialogElement | undefined = $state();

	// The native modal dialog traps focus, makes the page behind it inert,
	// closes on Escape and returns focus to the control that opened it.
	$effect(() => {
		if (!element) return;
		if (open && !element.open) element.showModal();
		if (!open && element.open) element.close();
	});

	function handleClose() {
		open = false;
		onclose?.();
	}

	function closeOnBackdrop(event: MouseEvent) {
		if (event.target === element) element?.close();
	}
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -->
<dialog
	bind:this={element}
	class="rk-dialog"
	aria-labelledby="{id}-title"
	onclose={handleClose}
	onclick={closeOnBackdrop}
>
	<div class="rk-dialog__body">
		<h2 class="rk-dialog__title" id="{id}-title">{title}</h2>
		{#if children}
			<div class="rk-dialog__content">{@render children()}</div>
		{/if}
		{#if actions}
			<div class="rk-dialog__actions">{@render actions()}</div>
		{/if}
	</div>
</dialog>
