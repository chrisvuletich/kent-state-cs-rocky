<script lang="ts">
	import '$lib/styles/components/modules/sidebar.css';
	import { page } from '$app/state';
	import { browser } from '$app/env';
	import { onDestroy, onMount, tick } from 'svelte';
	import { fetchCourses } from '$lib/api/content';
	import type { Course } from '$lib/types/course';
	import { openCourseComposer } from '$lib/stores/courseComposerStore';
	import { framesForRole, toFrameLabel, type FrameName } from '$lib/types/frame';
	import { sidebarOpen } from '$lib/stores/sidebarStore';
	import { appHref, courseParamFromPathname, parseCourseId } from '$lib/navigation/appRoute';
	import { focusScope } from '$lib/actions/focusScope';
	import { activeTheme, applyThemePreference, setThemePreference } from '$lib/stores/themeStore';
	import type { ThemePreference } from '$lib/settings/userSettings';

	const frameIcons: Record<FrameName, string> = {
		dashboard: '/dashboard-icon.svg',
		analytics: '/analytics-icon.svg',
		users: '/users-icon.svg',
		courses: '/courses-icon.svg',
		admin: '/admin-icon.svg',
		audit: '/analytics-icon.svg',
		'api-keys': '/api-key-icon.svg',
		account: '/account-icon.svg',
		chat: '/chat-icon.svg',
		help: '/help-icon.svg'
	};

	const isAdmin = $derived(Boolean(page.data.currentUser?.isAdmin));
	const currentUserDisplayName = $derived(page.data.currentUser?.displayName?.trim() || '');
	const currentUserFirstName = $derived(page.data.currentUser?.firstName?.trim() || '');
	const currentUserLastName = $derived(page.data.currentUser?.lastName?.trim() || '');
	const currentUserId = $derived(page.data.currentUser?.id?.trim().toLowerCase() || '');
	const currentUserFullName = $derived(
		[currentUserFirstName, currentUserLastName]
			.filter((value) => value.length > 0)
			.join(' ')
			.trim()
	);
	const currentUserEmail = $derived(page.data.currentUser?.email?.trim().toLowerCase() || '');
	const allowedFrames = $derived(framesForRole(isAdmin));
	// Destinations are grouped so an admin does not face one long flat list.
	// Account lives in the account menu at the foot of the sidebar.
	const generalFrames: FrameName[] = ['dashboard', 'chat'];
	const manageFrames: FrameName[] = ['users', 'admin', 'api-keys'];
	const monitorFrames: FrameName[] = ['analytics', 'audit'];
	const navigationGroups = $derived(
		[
			{ label: 'Manage', frames: manageFrames.filter((frame) => allowedFrames.includes(frame)) },
			{ label: 'Monitor', frames: monitorFrames.filter((frame) => allowedFrames.includes(frame)) }
		].filter((group) => group.frames.length > 0)
	);
	const visibleGeneralFrames = $derived(
		generalFrames.filter((frame) => allowedFrames.includes(frame))
	);
	const roleLabel = $derived.by(() => {
		const role = page.data.currentUser?.role;
		if (role === 'admin') return 'Admin';
		if (role === 'instructor') return 'Instructor';
		return 'Student';
	});
	const accountName = $derived(
		currentUserDisplayName || currentUserFullName || currentUserEmail || 'Your account'
	);
	const accountInitials = $derived(
		accountName
			.split(/\s+/)
			.map((part: string) => part.charAt(0))
			.join('')
			.slice(0, 2)
			.toUpperCase()
	);
	const profilePicture = $derived(page.data.userSettings?.profilePicture as string | undefined);
	const canCreateCourse = $derived(isAdmin);
	let activeFrame = $derived(page.data.initialFrame as FrameName);
	let activeCourseId = $derived(parseCourseId(courseParamFromPathname(page.url.pathname)));
	let courseMenuOpen = $state(false);
	let courseMenuLoading = $state(false);
	let courseMenuError = $state<string | null>(null);
	let visibleCourses = $state<Course[]>([]);
	let courseTabGroupElement: HTMLDivElement | null = null;
	let courseDisclosureButton = $state<HTMLButtonElement | null>(null);
	let courseMenuElement = $state<HTMLDivElement | null>(null);
	let isMobile = $state(false);
	let accountMenuOpen = $state(false);
	let accountGroupElement: HTMLDivElement | null = null;
	let accountMenuButton = $state<HTMLButtonElement | null>(null);
	let themePreference = $state<ThemePreference>('light');
	let themeError = $state<string | null>(null);
	let themeSaving = false;
	let unsubscribeTheme: (() => void) | null = null;
	let mobileMediaQuery: MediaQueryList | null = null;

	function focusFirstCourseMenuItem() {
		const firstVisibleItem = Array.from(
			courseMenuElement?.querySelectorAll<HTMLElement>('button, a[href]') ?? []
		).find((item) => item.getClientRects().length > 0);
		firstVisibleItem?.focus();
	}

	function handleViewportChange(event: MediaQueryListEvent | MediaQueryList) {
		isMobile = event.matches;
		if (!isMobile) {
			sidebarOpen.set(false);
		}
	}

	function handleDocumentPointerDown(event: PointerEvent) {
		const target = event.target;
		if (!(target instanceof Node)) {
			return;
		}

		if (accountMenuOpen && !accountGroupElement?.contains(target)) {
			accountMenuOpen = false;
		}

		if (courseMenuOpen && !courseTabGroupElement?.contains(target)) {
			courseMenuOpen = false;
		}
	}

	async function loadCourseMenuData() {
		courseMenuLoading = true;
		courseMenuError = null;

		try {
			visibleCourses = await fetchCourses();
		} catch (error) {
			courseMenuError =
				error instanceof Error ? error.message : 'Unable to load your courses right now.';
		} finally {
			courseMenuLoading = false;
			await tick();
			if (courseMenuOpen && !courseMenuElement?.contains(document.activeElement)) {
				focusFirstCourseMenuItem();
			}
		}
	}

	onMount(() => {
		void loadCourseMenuData();
		if (browser) {
			themePreference =
				document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
			unsubscribeTheme = activeTheme.subscribe((theme) => {
				if (theme) themePreference = theme;
			});
			mobileMediaQuery = window.matchMedia('(max-width: 768px)');
			handleViewportChange(mobileMediaQuery);
			mobileMediaQuery.addEventListener('change', handleViewportChange);
			document.addEventListener('pointerdown', handleDocumentPointerDown, true);
		}
	});

	onDestroy(() => {
		if (browser) {
			unsubscribeTheme?.();
			mobileMediaQuery?.removeEventListener('change', handleViewportChange);
			document.removeEventListener('pointerdown', handleDocumentPointerDown, true);
		}
	});

	async function toggleCourseMenu() {
		if (courseMenuOpen) {
			courseMenuOpen = false;
			return;
		}

		courseMenuOpen = true;
		accountMenuOpen = false;
		if (!courseMenuLoading) void loadCourseMenuData();
		await tick();
		focusFirstCourseMenuItem();
	}

	async function closeCourseMenu(restoreFocus = false) {
		courseMenuOpen = false;
		if (restoreFocus) {
			await tick();
			courseDisclosureButton?.focus();
		}
	}

	async function closeAccountMenu(restoreFocus = false) {
		accountMenuOpen = false;
		if (restoreFocus) {
			await tick();
			accountMenuButton?.focus();
		}
	}

	async function toggleAccountMenu() {
		accountMenuOpen = !accountMenuOpen;
		if (!accountMenuOpen) return;
		courseMenuOpen = false;
		// The menu sits above its button, so Tab would leave it. Start inside it.
		await tick();
		accountGroupElement?.querySelector<HTMLElement>('.sidebar-account-menu-item')?.focus();
	}

	function handleAccountFocusOut(event: FocusEvent) {
		if (
			accountMenuOpen &&
			(!(event.relatedTarget instanceof Node) ||
				!accountGroupElement?.contains(event.relatedTarget))
		) {
			accountMenuOpen = false;
		}
	}

	async function toggleTheme() {
		if (themeSaving) return;
		const previous = themePreference;
		themeSaving = true;
		themeError = null;
		try {
			await setThemePreference(previous === 'dark' ? 'light' : 'dark');
		} catch {
			applyThemePreference(previous);
			themeError = 'The theme could not be saved. Try again.';
		} finally {
			themeSaving = false;
		}
	}

	function handleSidebarEscape() {
		if (accountMenuOpen) {
			void closeAccountMenu(true);
			return;
		}
		if (courseMenuOpen) {
			void closeCourseMenu(true);
			return;
		}
		sidebarOpen.set(false);
	}

	function handleSidebarKeydown(event: KeyboardEvent) {
		if (isMobile || event.key !== 'Escape') return;
		if (accountMenuOpen) {
			event.preventDefault();
			void closeAccountMenu(true);
		} else if (courseMenuOpen) {
			event.preventDefault();
			void closeCourseMenu(true);
		}
	}

	function handleCourseMenuFocusOut(event: FocusEvent) {
		if (
			courseMenuOpen &&
			(!(event.relatedTarget instanceof Node) ||
				!courseTabGroupElement?.contains(event.relatedTarget))
		) {
			courseMenuOpen = false;
		}
	}

	function closeCourseNavigation() {
		courseMenuOpen = false;
		sidebarOpen.set(false);
	}

	function closeSidebar() {
		accountMenuOpen = false;
		courseMenuOpen = false;
		sidebarOpen.set(false);
	}

	function hrefForFrame(frame: FrameName): string {
		return appHref(page.url, { frame });
	}

	function hrefForCourse(courseId: number): string {
		return appHref(page.url, { frame: 'courses', courseId });
	}

	function openCreateCourseComposer() {
		if (!canCreateCourse) {
			return;
		}
		courseMenuOpen = false;
		openCourseComposer(courseDisclosureButton);
	}

	function iconForFrame(frame: FrameName): string {
		return frameIcons[frame];
	}

	function getCourseRoleTag(course: Course): string {
		const instructorIdentifiers = [course.instructorId, course.instructorEmail]
			.map((value) => value?.trim().toLowerCase() || '')
			.filter((value) => value.length > 0);
		const teacherAssistantIdentifiers = [...(course.taIds || []), ...(course.taEmails || [])]
			.map((value) => value?.trim().toLowerCase() || '')
			.filter((value) => value.length > 0);

		const currentIdentifiers = [currentUserId, currentUserEmail].filter(
			(value) => value.length > 0
		);
		if (currentIdentifiers.some((identifier) => instructorIdentifiers.includes(identifier))) {
			return 'Instructor';
		}
		if (currentIdentifiers.some((identifier) => teacherAssistantIdentifiers.includes(identifier))) {
			return 'Teaching assistant';
		}
		return '';
	}
</script>

{#snippet frameLink(frame: FrameName)}
	<a
		href={hrefForFrame(frame)}
		class="nav-link"
		class:active={activeFrame === frame}
		aria-current={activeFrame === frame ? 'page' : undefined}
		onclick={closeSidebar}
	>
		<img class="nav-link-icon" src={iconForFrame(frame)} alt="" aria-hidden="true" />
		<span class="nav-link-label">{toFrameLabel(frame)}</span>
	</a>
{/snippet}

{#if $sidebarOpen}
	<div
		class="sidebar-backdrop"
		data-focus-scope-allow
		onclick={closeSidebar}
		aria-hidden="true"
	></div>
{/if}

<nav
	id="rocky-sidebar-navigation"
	class="sidebar"
	class:open={$sidebarOpen}
	aria-label="Main"
	inert={isMobile && !$sidebarOpen}
	aria-hidden={isMobile && !$sidebarOpen ? 'true' : undefined}
	onkeydown={handleSidebarKeydown}
	use:focusScope={{
		active: isMobile && $sidebarOpen,
		initialFocus: '[aria-current="page"]',
		onEscape: handleSidebarEscape
	}}
>
	<div class="sidebar-brand">
		<span class="sidebar-brand-mark" aria-hidden="true"></span>
		<span class="sidebar-brand-text">
			<span class="sidebar-brand-name">Rocky</span>
			<span class="sidebar-brand-sub">Kent State Computer Science</span>
		</span>
	</div>

	{#if allowedFrames.includes('chat')}
		<a href={hrefForFrame('chat')} class="sidebar-new-chat" onclick={closeSidebar}>
			<span aria-hidden="true">+</span> New chat
		</a>
	{/if}

	<div class="sidebar-navigation">
		{#each visibleGeneralFrames as frame (frame)}
			{@render frameLink(frame)}
		{/each}

		<div
			class="course-tab-group"
			bind:this={courseTabGroupElement}
			onfocusout={handleCourseMenuFocusOut}
		>
			<button
				bind:this={courseDisclosureButton}
				class="nav-link"
				class:active={activeFrame === 'courses'}
				type="button"
				aria-expanded={courseMenuOpen}
				aria-controls="rocky-course-menu"
				aria-current={activeFrame === 'courses' && activeCourseId === null ? 'page' : undefined}
				onclick={toggleCourseMenu}
			>
				<img class="nav-link-icon" src={iconForFrame('courses')} alt="" aria-hidden="true" />
				<span class="nav-link-label">{toFrameLabel('courses')}</span>
				<span class="nav-link-chevron" aria-hidden="true"></span>
			</button>
			{#if courseMenuOpen}
				<div
					bind:this={courseMenuElement}
					id="rocky-course-menu"
					class="course-popout"
					role="group"
					aria-label="Course list"
				>
					<div class="course-popout-header">
						<span>Courses</span>
						{#if canCreateCourse}
							<button
								type="button"
								class="list-go-btn course-popout-create-btn"
								onclick={openCreateCourseComposer}>Create</button
							>
						{/if}
					</div>
					{#if courseMenuLoading}
						<p class="course-popout-state">Loading courses...</p>
					{:else if courseMenuError}
						<p class="course-popout-state">{courseMenuError}</p>
					{:else if visibleCourses.length === 0}
						<p class="course-popout-state">You are not in any courses yet.</p>
					{:else}
						<div class="course-popout-list">
							{#each visibleCourses as course (course.id)}
								<a
									href={hrefForCourse(course.id)}
									class="course-popout-item"
									class:active={activeCourseId === course.id}
									aria-current={activeFrame === 'courses' && activeCourseId === course.id
										? 'page'
										: undefined}
									onclick={closeCourseNavigation}
								>
									<span class="course-dot" style={`background-color: ${course.color};`}></span>
									<span class="course-item-text">
										<span class="course-item-name">{course.name}</span>
										{#if course.code?.trim()}
											<span class="course-item-meta">{course.code}</span>
										{/if}
										{#if getCourseRoleTag(course)}
											<span class="course-role-tag course-role-tag-popout"
												>{getCourseRoleTag(course)}</span
											>
										{/if}
									</span>
								</a>
							{/each}
						</div>
					{/if}
				</div>
			{/if}
		</div>

		{#if allowedFrames.includes('help')}
			{@render frameLink('help')}
		{/if}

		{#each navigationGroups as group (group.label)}
			<div class="sidebar-group-label">{group.label}</div>
			{#each group.frames as frame (frame)}
				{@render frameLink(frame)}
			{/each}
		{/each}
	</div>

	<div class="sidebar-footer" bind:this={accountGroupElement} onfocusout={handleAccountFocusOut}>
		{#if accountMenuOpen}
			<div
				id="rocky-account-menu"
				class="sidebar-account-menu"
				role="group"
				aria-label="Account options"
			>
				<a
					href={hrefForFrame('account')}
					class="sidebar-account-menu-item"
					aria-current={activeFrame === 'account' ? 'page' : undefined}
					onclick={closeSidebar}>Account</a
				>
				<button type="button" class="sidebar-account-menu-item" onclick={toggleTheme}>
					{themePreference === 'dark' ? 'Use light theme' : 'Use dark theme'}
				</button>
				{#if themeError}
					<p class="sidebar-account-menu-error" role="alert">{themeError}</p>
				{/if}
				<a href="/logout" class="sidebar-account-menu-item" data-sveltekit-reload>Log out</a>
			</div>
		{/if}
		<button
			bind:this={accountMenuButton}
			type="button"
			class="sidebar-account-button"
			class:active={activeFrame === 'account'}
			aria-expanded={accountMenuOpen}
			aria-controls="rocky-account-menu"
			aria-label={`Account menu for ${accountName}`}
			onclick={toggleAccountMenu}
		>
			{#if profilePicture}
				<img class="sidebar-account-avatar" src={profilePicture} alt="" />
			{:else}
				<span class="sidebar-account-avatar sidebar-account-avatar-initials" aria-hidden="true"
					>{accountInitials}</span
				>
			{/if}
			<span class="sidebar-account-identity">
				<span class="sidebar-account-name">{accountName}</span>
				<span class="sidebar-account-role">{roleLabel}</span>
			</span>
			<span class="sidebar-account-chevron" aria-hidden="true"></span>
		</button>
	</div>
</nav>
