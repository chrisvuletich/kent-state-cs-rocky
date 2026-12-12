<script lang="ts">
	import { onDestroy } from 'svelte';
	import hljs from 'highlight.js/lib/common';
	import '$lib/styles/components/modules/code-highlight.css';

	export let lang: string;
	export let text: string;

	let copied = false;
	let copyError = false;
	let resetTimer: ReturnType<typeof setTimeout>;

	// Only a language the block names is highlighted; guessing is slow and often wrong.
	function languageOf(value: string): string {
		return (value || '').trim().split(/\s+/)[0].toLowerCase();
	}

	$: language = languageOf(lang);
	// A block that is still being streamed changes on every token. Highlighting it
	// each time repeats the whole block, so wait until the text has settled.
	let highlighted: string | null = highlight(text, languageOf(lang));
	let highlightedSource = text;
	let highlightedLanguage = languageOf(lang);
	let highlightTimer: ReturnType<typeof setTimeout>;
	$: if (text !== highlightedSource || language !== highlightedLanguage) {
		const nextText = text;
		const nextLanguage = language;
		highlightedSource = nextText;
		highlightedLanguage = nextLanguage;
		highlighted = null;
		clearTimeout(highlightTimer);
		highlightTimer = setTimeout(() => {
			highlighted = highlight(nextText, nextLanguage);
		}, 150);
	}

	function highlight(source: string, name: string): string | null {
		if (!name || !hljs.getLanguage(name)) return null;
		try {
			// highlight.js escapes the source, so its output is safe to insert as HTML.
			return hljs.highlight(source, { language: name, ignoreIllegals: true }).value;
		} catch {
			return null;
		}
	}

	onDestroy(() => {
		clearTimeout(highlightTimer);
		clearTimeout(resetTimer);
	});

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
