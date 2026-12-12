<script lang="ts">
	import '$lib/styles/components/modules/topbar.css';
	import { sidebarOpen } from '$lib/stores/sidebarStore';

	function toggleSidebar() {
		sidebarOpen.update((open) => !open);
	}
</script>

<!-- Shown only on small screens, where the sidebar becomes a drawer. -->
<header class="topbar">
	<button
		class="hamburger"
		aria-label={$sidebarOpen ? 'Close navigation menu' : 'Open navigation menu'}
		aria-expanded={$sidebarOpen}
		aria-controls="rocky-sidebar-navigation"
		onclick={toggleSidebar}
	>
		<img src="/navbar.svg" alt="" />
	</button>
	<span class="brand-name">Rocky</span>
</header>
