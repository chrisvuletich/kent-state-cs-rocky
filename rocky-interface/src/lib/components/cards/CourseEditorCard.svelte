<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import {
		COURSE_EDITOR_SEMESTER_TERMS,
		COURSE_EDITOR_SEMESTER_YEAR_MAX,
		COURSE_EDITOR_SEMESTER_YEAR_MIN
	} from '$lib/config/courseEditor';
	import type { User } from '$lib/types/user';
	import CourseColorPicker from '$lib/components/widgets/CourseColorPicker.svelte';

	type CourseEditorForm = {
		name: string;
		code: string;
		semester: string;
		color: string;
		instructorId: string;
		taIds: string[];
	};

	export let title = 'Course';
	export let submitLabel = 'Save';
	export let form: CourseEditorForm;
	export let users: User[] = [];
	export let idPrefix = 'course-editor';
	export let useSemesterPicker = false;
	export let readOnly = false;
	export let semesterYearMin = COURSE_EDITOR_SEMESTER_YEAR_MIN;
	export let semesterYearMax = COURSE_EDITOR_SEMESTER_YEAR_MAX;
	export let semesterTerms: string[] = COURSE_EDITOR_SEMESTER_TERMS;

	let selectedSemesterTerm = 'none';
	let selectedSemesterYear = COURSE_EDITOR_SEMESTER_YEAR_MIN;
	let lastParsedSemester = '';
	let lastValidatedForm: CourseEditorForm | undefined;
	let nameError = '';
	let instructorError = '';

	$: accounts = users.filter((user) => user.email.trim() && user.email !== 'N/A');
	$: availableTeacherAssistants = accounts.filter(
		(user) => !user.isAdmin && user.id !== form.instructorId
	);
	$: normalizedTaIds = [...new Set(form.taIds.filter((id) => id && id !== form.instructorId))];
	$: if (normalizedTaIds.length !== form.taIds.length) {
		form.taIds = normalizedTaIds;
	}
	$: if (form !== lastValidatedForm) {
		lastValidatedForm = form;
		nameError = '';
		instructorError = '';
	}

	const dispatch = createEventDispatcher<{ submit: void }>();

	function clampSemesterYear(value: number): number {
		if (!Number.isFinite(value)) {
			return semesterYearMin;
		}
		if (value < semesterYearMin) {
			return semesterYearMin;
		}
		if (value > semesterYearMax) {
			return semesterYearMax;
		}
		return Math.floor(value);
	}

	function toSemesterTitle(value: string): string {
		if (!value) {
			return '';
		}
		return `${value.charAt(0).toUpperCase()}${value.slice(1)}`;
	}

	function parseSemester(semesterValue: string): { term: string; year: number } {
		const fallbackYear = clampSemesterYear(new Date().getFullYear());
		const normalized = semesterValue.trim();
		if (!normalized) {
			return { term: 'none', year: fallbackYear };
		}
		if (normalized.toLowerCase() === 'none') {
			return { term: 'none', year: fallbackYear };
		}

		const [termRaw, yearRaw] = normalized.split(/\s+/, 2);
		const term = (termRaw || '').trim().toLowerCase();
		const parsedYear = Number(yearRaw);

		return {
			term: semesterTerms.includes(term) ? term : 'none',
			year: clampSemesterYear(parsedYear)
		};
	}

	function updateSemesterFromControls() {
		if (!useSemesterPicker) {
			return;
		}

		if (selectedSemesterTerm === 'none') {
			form.semester = 'None';
			lastParsedSemester = form.semester;
			return;
		}

		selectedSemesterYear = clampSemesterYear(selectedSemesterYear);
		form.semester = `${toSemesterTitle(selectedSemesterTerm)} ${selectedSemesterYear}`.trim();
		lastParsedSemester = form.semester;
	}

	$: if (useSemesterPicker && form.semester !== lastParsedSemester) {
		const parsed = parseSemester(form.semester);
		selectedSemesterTerm = parsed.term;
		selectedSemesterYear = parsed.year;
		lastParsedSemester = form.semester;
	}

	$: if (useSemesterPicker && !semesterTerms.includes(selectedSemesterTerm)) {
		selectedSemesterTerm = 'none';
		updateSemesterFromControls();
	}

	$: if (useSemesterPicker && selectedSemesterTerm === 'none') {
		selectedSemesterYear = clampSemesterYear(selectedSemesterYear);
	}

	function submitForm() {
		if (!form.name.trim()) {
			nameError = 'Course name is required.';
			return;
		}
		if (!form.instructorId.trim()) {
			instructorError = 'Select an instructor for this course.';
			return;
		}
		if (useSemesterPicker) {
			updateSemesterFromControls();
		}
		dispatch('submit');
	}

	function isTeacherAssistantSelected(userId: string): boolean {
		return form.taIds.includes(userId);
	}

	function toggleTeacherAssistant(userId: string) {
		if (form.taIds.includes(userId)) {
			form.taIds = form.taIds.filter((id) => id !== userId);
			return;
		}
		form.taIds = [...form.taIds, userId];
	}
</script>

<div class="course-panel">
	<h3>{title}</h3>
	<div class="course-edit-grid">
		<div class="form-group">
			<label class="form-label" for={`${idPrefix}-name-input`}>Course Name</label>
			{#if readOnly}
				<div class="text-input course-locked-field">{form.name || 'N/A'}</div>
			{:else}
				<input
					id={`${idPrefix}-name-input`}
					class="text-input"
					type="text"
					bind:value={form.name}
					required
					aria-invalid={nameError ? 'true' : undefined}
					aria-describedby={nameError ? `${idPrefix}-name-error` : undefined}
					oninput={() => {
						if (form.name.trim()) nameError = '';
					}}
				/>
				{#if nameError}
					<p id={`${idPrefix}-name-error`} class="field-error" role="alert">{nameError}</p>
				{/if}
			{/if}
		</div>
		<div class="form-group">
			<label class="form-label" for={`${idPrefix}-code-input`}>Course ID</label>
			{#if readOnly}
				<div class="text-input course-locked-field">{form.code || 'N/A'}</div>
			{:else}
				<input
					id={`${idPrefix}-code-input`}
					class="text-input"
					type="text"
					bind:value={form.code}
					placeholder="Optional"
				/>
			{/if}
		</div>
		{#if useSemesterPicker}
			<div class="form-group">
				<label class="form-label" for={`${idPrefix}-semester-term-select`}>Semester</label>
				{#if readOnly}
					<div class="text-input course-locked-field">{form.semester || 'None'}</div>
				{:else}
					<div class="course-semester-row">
						<select
							id={`${idPrefix}-semester-term-select`}
							class="text-input"
							bind:value={selectedSemesterTerm}
							onchange={updateSemesterFromControls}
						>
							{#each semesterTerms as term}
								<option value={term}>{toSemesterTitle(term)}</option>
							{/each}
						</select>
						<input
							id={`${idPrefix}-semester-year-input`}
							class="text-input"
							type="number"
							aria-label="Semester year"
							min={semesterYearMin}
							max={semesterYearMax}
							bind:value={selectedSemesterYear}
							disabled={selectedSemesterTerm === 'none'}
							class:is-disabled={selectedSemesterTerm === 'none'}
							onchange={updateSemesterFromControls}
						/>
					</div>
				{/if}
			</div>
		{:else}
			<div class="form-group">
				<label class="form-label" for={`${idPrefix}-semester-input`}>Semester</label>
				{#if readOnly}
					<div class="text-input course-locked-field">{form.semester || 'None'}</div>
				{:else}
					<input
						id={`${idPrefix}-semester-input`}
						class="text-input"
						type="text"
						bind:value={form.semester}
					/>
				{/if}
			</div>
		{/if}
		<div class="form-group">
			<label class="form-label" for={`${idPrefix}-instructor-select`}>Instructor</label>
			{#if readOnly}
				<div class="text-input course-locked-field">
					{users.find((user) => user.id === form.instructorId)?.displayName || 'None'}
				</div>
			{:else}
				<select
					id={`${idPrefix}-instructor-select`}
					class="text-input"
					bind:value={form.instructorId}
					required
					aria-invalid={instructorError ? 'true' : undefined}
					aria-describedby={instructorError ? `${idPrefix}-instructor-error` : undefined}
					onchange={() => {
						instructorError = '';
					}}
				>
					<option value="" disabled>Select an instructor</option>
					{#each accounts as user}
						<option value={user.id} disabled={!user.isActive}>
							{user.displayName === 'N/A' ? user.email : user.displayName}
						</option>
					{/each}
				</select>
				{#if instructorError}
					<p id={`${idPrefix}-instructor-error`} class="field-error" role="alert">
						{instructorError}
					</p>
				{/if}
			{/if}
		</div>
		<div class="form-group">
			<span id={`${idPrefix}-color-label`} class="form-label">Course Color</span>
			{#if readOnly}
				<div class="text-input course-locked-field">{form.color || 'N/A'}</div>
			{:else}
				<CourseColorPicker bind:value={form.color} labelledBy={`${idPrefix}-color-label`} />
			{/if}
		</div>
		<div class="form-group">
			<span id={`${idPrefix}-ta-label`} class="form-label">Teaching assistant</span>
			{#if readOnly}
				<div class="text-input course-locked-field">
					{#if normalizedTaIds.length === 0}
						None
					{:else}
						{normalizedTaIds
							.map((taId) => users.find((user) => user.id === taId)?.displayName || taId)
							.join(', ')}
					{/if}
				</div>
			{:else}
				<details
					id={`${idPrefix}-ta-dropdown`}
					class="course-ta-dropdown"
					aria-labelledby={`${idPrefix}-ta-label`}
				>
					<summary class="course-ta-summary">{form.taIds.length} selected</summary>
					<div class="course-ta-list" role="listbox" aria-multiselectable="true">
						{#if availableTeacherAssistants.length === 0}
							<p class="course-ta-empty">No available users.</p>
						{:else}
							{#each availableTeacherAssistants as user}
								<label class="course-ta-item">
									<input
										type="checkbox"
										checked={isTeacherAssistantSelected(user.id)}
										onchange={() => toggleTeacherAssistant(user.id)}
									/>
									<span>{user.displayName}</span>
								</label>
							{/each}
						{/if}
					</div>
				</details>
			{/if}
		</div>
	</div>
	<div class="course-edit-actions">
		{#if readOnly}
			<p class="section-text">Course is closed. Settings are read-only.</p>
		{:else}
			<button type="button" class="view-btn" onclick={submitForm}>{submitLabel}</button>
		{/if}
	</div>
</div>
