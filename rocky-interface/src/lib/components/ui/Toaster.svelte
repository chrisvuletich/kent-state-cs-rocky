<script lang="ts">
	import '$lib/styles/components/modules/ui.css';
	import { dismissToast, toasts } from './toasts';

	function runAction(id: number, action?: () => void) {
		action?.();
		dismissToast(id);
	}
</script>

<!-- Mount once near the root. Screen readers announce each new message. -->
<div class="rk-toaster" role="status" aria-live="polite">
	{#each $toasts as toast (toast.id)}
		<div class="rk-toast">
			<span class="rk-toast__message">{toast.message}</span>
			{#if toast.actionLabel}
				<button
					type="button"
					class="rk-toast__button rk-toast__button--action"
					onclick={() => runAction(toast.id, toast.onAction)}
				>
					{toast.actionLabel}
				</button>
			{/if}
			<button type="button" class="rk-toast__button" onclick={() => dismissToast(toast.id)}>
				Dismiss
			</button>
		</div>
	{/each}
</div>
