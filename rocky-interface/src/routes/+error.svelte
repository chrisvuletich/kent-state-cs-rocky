<script lang="ts">
	import { page } from '$app/state';

	let notFound = $derived(page.status === 404);
	let heading = $derived(notFound ? 'Page not found' : 'Something went wrong');
</script>

<svelte:head>
	<title>{heading} | Rocky</title>
</svelte:head>

<section class="error-page">
	<div class="error-card">
		<p class="error-eyebrow">Rocky · {page.status}</p>
		<h1>{heading}</h1>
		<p class="error-message">
			{#if notFound}
				There is no page at this address. It may have been mistyped, or the link may be out of date.
			{:else}
				Rocky could not load this page. Try again in a moment.
			{/if}
		</p>
		<a class="error-action" href="/dashboard" data-sveltekit-reload>Go to dashboard</a>
	</div>
</section>

<style>
	.error-page {
		display: grid;
		min-height: 100vh;
		min-height: 100dvh;
		place-items: center;
		padding: var(--space-2xl);
		background: var(--rk-ground);
	}

	.error-card {
		width: min(100%, 32rem);
		padding: clamp(1.5rem, 5vw, 2.5rem);
		border: 1px solid var(--rk-border);
		border-radius: var(--rk-radius-card);
		background: var(--rk-surface);
		color: var(--rk-text);
		text-align: center;
	}

	.error-eyebrow {
		margin: 0 0 var(--space-sm);
		color: var(--rk-text-muted);
		font-size: var(--rk-text-sm);
		font-weight: var(--font-weight-semibold);
	}

	.error-card h1 {
		margin: 0 0 var(--space-md);
		font-size: var(--rk-text-2xl, 1.75rem);
		line-height: var(--line-height-tight);
	}

	.error-message {
		margin: 0 0 var(--space-xl);
		color: var(--rk-text-muted);
		line-height: var(--line-height-relaxed);
	}

	.error-action {
		display: inline-flex;
		align-items: center;
		min-height: 40px;
		padding: 0 var(--space-xl);
		border-radius: var(--rk-radius-control);
		background: var(--rk-brand);
		color: var(--rk-on-brand);
		font-weight: var(--font-weight-semibold);
		text-decoration: none;
	}

	.error-action:hover {
		background: var(--rk-brand-hover);
	}
</style>
