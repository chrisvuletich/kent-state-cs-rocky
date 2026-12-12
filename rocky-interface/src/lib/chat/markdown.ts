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

type InlineToken = { type: string; raw: string; text: string; displayMode: boolean };
type InlineExtension = {
	level: string;
	start: (src: string) => number | undefined;
	tokenizer: (this: unknown, src: string) => InlineToken | undefined;
};

// Display maths written inside a sentence or list item: "so $$x = 1$$ holds".
// The library only accepts these forms at the start of a line.
// (The parser breaks the line before each $$, so the rules allow line breaks.)
const inlineDisplayDollarRule = /^\$\$(?!\$)((?:\\.|[^\\$])+?)\$\$/;
const inlineDisplayBracketRule = /^\\\[((?:\\[^\]]|[^\\])+?)\\\]/;

function chatMaths() {
	const extension = markedKatex({ singleDollarInline: true });
	const inline = (extension.extensions as unknown as InlineExtension[]).find(
		(candidate) => candidate.level === 'inline'
	);
	if (!inline) return extension;

	const libraryStart = inline.start;
	const libraryTokenizer = inline.tokenizer;

	inline.start = (src) => {
		const fromLibrary = libraryStart(src);
		const bracket = src.indexOf('\\[');
		if (bracket === -1) return fromLibrary;
		return fromLibrary === undefined ? bracket : Math.min(fromLibrary, bracket);
	};

	inline.tokenizer = function (src) {
		const display = src.match(inlineDisplayDollarRule) ?? src.match(inlineDisplayBracketRule);
		if (display && display[1].trim()) {
			return { type: 'inlineKatex', raw: display[0], text: display[1].trim(), displayMode: true };
		}

		const token = libraryTokenizer.call(this, src);
		// Maths never has a space just inside its dollar signs, but "5$ and 10$" does.
		if (token && /^\$\s|\s\$$/.test(token.raw)) return undefined;
		return token;
	};

	return extension;
}

// Models write maths as \( \), \[ \], $$ $$ and often $ $. The single-dollar
// rule needs a word boundary after the closing sign, so prices such as $5 stay text.
export const chatMarkdownExtensions = [chatMaths()];
