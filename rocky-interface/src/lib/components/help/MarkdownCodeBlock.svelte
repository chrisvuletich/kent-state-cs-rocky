<script lang="ts">
	import hljs from 'highlight.js/lib/common';
	import '$lib/styles/components/modules/code-highlight.css';

	export let lang: string;
	export let text: string;

	let copied = false;
	let copyError = false;
	let resetTimer: ReturnType<typeof setTimeout>;

	// Only a language the block names is highlighted; guessing is slow and often wrong.
	$: language = (lang || '').trim().split(/\s+/)[0].toLowerCase();
	$: highlighted = highlight(text, language);

	function highlight(source: string, name: string): string | null {
		if (!name || !hljs.getLanguage(name)) return null;
		try {
			// highlight.js escapes the source, so its output is safe to insert as HTML.
			return hljs.highlight(source, { language: name, ignoreIllegals: true }).value;
		} catch {
			return null;
		}
	}

	async function copyCode() {
		try {
			await navigator.clipboard.writeText(text);
			copied = true;
			copyError = false;
		} catch {
			copied = false;
			copyError = true;
		}

		clearTimeout(resetTimer);
		resetTimer = setTimeout(() => {
			copied = false;
			copyError = false;
		}, 1500);
	}
</script>

<div class="markdown-code-block">
	<button class="markdown-code-copy" type="button" onclick={copyCode} aria-label="Copy code block">
		{copied ? 'Copied' : copyError ? 'Copy failed' : 'Copy'}
	</button>
	<pre class={lang}><code
			>{#if highlighted !== null}<!-- eslint-disable-next-line svelte/no-at-html-tags -->{@html highlighted}{:else}{text}{/if}</code
		></pre>
</div>
