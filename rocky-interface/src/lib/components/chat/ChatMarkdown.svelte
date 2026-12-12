<script lang="ts">
	import SvelteMarkdown from '@humanspeak/svelte-markdown';
	// KaTeX ships its fonts in the package, so they are bundled here, not fetched from a CDN.
	import 'katex/dist/katex.min.css';
	import { chatMarkdownExtensions, chatMarkdownRenderers } from '$lib/chat/markdown';

	export let source: string;
</script>

<div class="chat-markdown">
	<SvelteMarkdown {source} renderers={chatMarkdownRenderers} extensions={chatMarkdownExtensions} />
</div>
