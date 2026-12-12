<script lang="ts">
	import '$lib/styles/routes/modules/ui-preview.css';
	import {
		Badge,
		Button,
		ConfirmDialog,
		DataTable,
		EmptyState,
		Field,
		SelectField,
		Skeleton,
		Tabs,
		Toaster,
		showToast
	} from '$lib/components/ui';

	let keyName = $state('Lab 4 notebook');
	let email = $state('mila.ross@');
	let role = $state('student');
	let confirmOpen = $state(false);
	let dark = $state(false);

	$effect(() => {
		dark = document.documentElement.getAttribute('data-theme') === 'dark';
	});

	function toggleTheme() {
		dark = !dark;
		document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
		document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
	}

	function confirmRemoval() {
		confirmOpen = false;
		showToast('Removed Mila Ross', {
			actionLabel: 'Undo',
			onAction: () => showToast('Mila Ross is back on the roster')
		});
	}
</script>

<svelte:head>
	<title>Rocky components</title>
</svelte:head>

<div class="ui-preview">
	<header class="ui-preview__header">
		<div>
			<h1>Rocky components</h1>
			<p>The shared pieces every screen is built from. Developer reference only.</p>
		</div>
		<Button onclick={toggleTheme}>{dark ? 'Switch to light' : 'Switch to dark'}</Button>
	</header>

	<section class="ui-preview__section" aria-labelledby="preview-buttons">
		<h2 id="preview-buttons">Buttons</h2>
		<div class="ui-preview__row">
			<Button variant="primary">Primary</Button>
			<Button>Secondary</Button>
			<Button variant="quiet">Quiet</Button>
			<Button variant="danger">Destructive</Button>
			<Button variant="danger-quiet">Remove</Button>
			<Button disabled>Disabled</Button>
			<Button variant="primary" busy>Saving</Button>
			<Button href="#preview-buttons">A link</Button>
		</div>
		<div class="ui-preview__row">
			<Button size="sm">Small, 32 high</Button>
			<Button>Standard, 40 high</Button>
			<Button size="lg">Phone, 44 high</Button>
		</div>
	</section>

	<section class="ui-preview__section" aria-labelledby="preview-fields">
		<h2 id="preview-fields">Fields</h2>
		<div class="ui-preview__grid">
			<Field label="Key name" bind:value={keyName} help="Only you see this name." />
			<Field
				label="Student email"
				type="email"
				bind:value={email}
				error="Enter the full address, for example name@example.edu."
			/>
			<SelectField label="Role" bind:value={role}>
				<option value="student">Student</option>
				<option value="assistant">Teaching assistant</option>
				<option value="instructor">Instructor</option>
			</SelectField>
			<Field label="Course code" value="CS 2410" disabled help="Set by the registrar." />
		</div>
	</section>

	<section class="ui-preview__section" aria-labelledby="preview-status">
		<h2 id="preview-status">Badges and tabs</h2>
		<div class="ui-preview__row">
			<Badge tone="success">Active</Badge>
			<Badge tone="warning">Suspended</Badge>
			<Badge tone="danger">Expired</Badge>
			<Badge>Revoked</Badge>
			<Badge tone="info">Instructor</Badge>
		</div>
		<Tabs
			label="Example sections"
			tabs={[
				{ label: 'Overview', href: '#overview' },
				{ label: 'Roster', href: '#roster', current: true },
				{ label: 'Usage', href: '#usage' },
				{ label: 'Settings', href: '#settings' }
			]}
		/>
	</section>

	<section class="ui-preview__section" aria-labelledby="preview-table">
		<h2 id="preview-table">Table</h2>
		<DataTable label="Example roster">
			<thead>
				<tr>
					<th scope="col">Person</th>
					<th scope="col">Role</th>
					<th scope="col" class="rk-table__num">Requests, 7 days</th>
					<th scope="col">Status</th>
					<th scope="col" class="rk-table__num">Action</th>
				</tr>
			</thead>
			<tbody>
				<tr aria-selected="true">
					<th scope="row">Mila Ross</th>
					<td>Student</td>
					<td class="rk-table__num">412</td>
					<td><Badge tone="success">Active</Badge></td>
					<td class="rk-table__num">
						<Button size="sm" variant="danger-quiet" onclick={() => (confirmOpen = true)}>
							Remove
						</Button>
					</td>
				</tr>
				<tr>
					<th scope="row">Priya Natarajan</th>
					<td>Student</td>
					<td class="rk-table__num">96</td>
					<td><Badge tone="warning">Suspended</Badge></td>
					<td class="rk-table__num"><Button size="sm" variant="danger-quiet">Remove</Button></td>
				</tr>
				<tr>
					<th scope="row">Deshawn Carter</th>
					<td>Student</td>
					<td class="rk-table__num rk-table__muted">0</td>
					<td><Badge>No key yet</Badge></td>
					<td class="rk-table__num"><Button size="sm" variant="danger-quiet">Remove</Button></td>
				</tr>
			</tbody>
		</DataTable>
	</section>

	<section class="ui-preview__section" aria-labelledby="preview-feedback">
		<h2 id="preview-feedback">Confirming, telling, waiting</h2>
		<div class="ui-preview__row">
			<Button variant="danger-quiet" onclick={() => (confirmOpen = true)}
				>Open a confirmation</Button
			>
			<Button onclick={() => showToast('Key copied')}>Show a message</Button>
		</div>
		<div class="ui-preview__grid">
			<EmptyState title="No keys yet" description="Create a key to use Rocky from your own code.">
				<Button variant="primary">Create key</Button>
			</EmptyState>
			<div class="ui-preview__card">
				<Skeleton label="Loading keys" />
			</div>
		</div>
	</section>
</div>

<ConfirmDialog
	bind:open={confirmOpen}
	title="Remove Mila Ross from CS 2410?"
	confirmLabel="Remove"
	destructive
	onconfirm={confirmRemoval}
>
	Their key for this course stops working right away. Their chats are not affected.
</ConfirmDialog>

<Toaster />
