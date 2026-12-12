import {
	buildUnsupportedHTML,
	defaultRenderers,
	type Renderers
} from '@humanspeak/svelte-markdown';
import { KatexRenderer, markedKatex } from '@humanspeak/svelte-markdown/extensions';
import MarkdownCodeBlock from '$lib/components/help/MarkdownCodeBlock.svelte';
import ChatMarkdownLink from '$lib/components/chat/ChatMarkdownLink.svelte';

export const chatMarkdownRenderers = {
	...defaultRenderers,
	code: MarkdownCodeBlock,
	link: ChatMarkdownLink,
	html: buildUnsupportedHTML(),
	inlineKatex: KatexRenderer,
	blockKatex: KatexRenderer
} as Renderers;

// Models write maths as \( \), \[ \], $$ $$ and often $ $. The single-dollar
// rule needs a word boundary after the closing sign, so prices such as $5 stay text.
export const chatMarkdownExtensions = [markedKatex({ singleDollarInline: true })];
