<script lang="ts">
	import { page } from '$app/state';
	import { onMount } from 'svelte';
	import { frameMap, frameTitles } from '$lib/navigation/frameRegistry';
	import type { FrameName } from '$lib/types/frame';
	import CourseComposerPopover from '$lib/components/CourseComposerPopover.svelte';

	let currentUser = $derived(page.data.currentUser);
	let resolvedFrame = $derived(page.data.initialFrame as FrameName);
	let ActiveView = $derived(frameMap[resolvedFrame]);
	let hydrated = $state(false);
	let courseRevision = $state(0);

	function refreshOpenCourses() {
		// Creating from the sidebar while already in Courses reuses its old list.
		if (resolvedFrame === 'courses') courseRevision += 1;
	}

	onMount(() => {
		hydrated = true;
	});
</script>

<svelte:head>
	<title>{frameTitles[resolvedFrame]} | Rocky</title>
</svelte:head>

{#if currentUser}
	<div
		class:chat-page-layout={resolvedFrame === 'chat'}
		class="page-layout"
		data-rocky-app-ready={hydrated ? 'true' : undefined}
	>
		<CourseComposerPopover onCreated={refreshOpenCourses} />
		<div class:chat-page-main={resolvedFrame === 'chat'} class="main-content">
			<div class="view-wrapper">
				{#key courseRevision}
					<ActiveView />
				{/key}
			</div>
		</div>
	</div>
{/if}
