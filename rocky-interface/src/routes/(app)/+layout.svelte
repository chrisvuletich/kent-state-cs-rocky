<script lang="ts">
	import { page } from '$app/state';
	import { onMount } from 'svelte';
	import Sidebar from '$lib/components/Sidebar.svelte';
	import Topbar from '$lib/components/Topbar.svelte';
	import CourseComposerPopover from '$lib/components/CourseComposerPopover.svelte';
	import { frameTitles } from '$lib/navigation/frameTitles';
	import type { FrameName } from '$lib/types/frame';

	let { children } = $props();
	let currentUser = $derived(page.data.currentUser);
	let frame = $derived(page.data.initialFrame as FrameName);
	let hydrated = $state(false);
	let courseRevision = $state(0);

	function refreshOpenCourses() {
		// Creating from the sidebar while already in Courses reuses its old list.
		if (frame === 'courses') courseRevision += 1;
	}

	onMount(() => {
		hydrated = true;
	});
</script>

<svelte:head>
	<title>{frameTitles[frame]} | Rocky</title>
</svelte:head>

<a class="skip-link" href="#main-content">Skip to content</a>
<Topbar />
<div class="app-shell">
	<Sidebar />
	<main id="main-content" class="app-content" tabindex="-1">
		{#if currentUser}
			<div
				class:chat-page-layout={frame === 'chat'}
				class="page-layout"
				data-rocky-app-ready={hydrated ? 'true' : undefined}
			>
				<CourseComposerPopover onCreated={refreshOpenCourses} />
				<div class:chat-page-main={frame === 'chat'} class="main-content">
					<div class="view-wrapper">
						{#key courseRevision}
							{@render children?.()}
						{/key}
					</div>
				</div>
			</div>
		{/if}
	</main>
</div>
