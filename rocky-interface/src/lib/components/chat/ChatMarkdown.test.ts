import { render } from 'svelte/server';
import { describe, expect, it } from 'vitest';
import ChatMarkdown from './ChatMarkdown.svelte';

describe('ChatMarkdown', () => {
	it('does not render raw interactive HTML from a model response', () => {
		const { body } = render(ChatMarkdown, {
			props: {
				source:
					'# Safe heading\n\n<iframe src="https://example.invalid"></iframe><form><button>Submit</button></form>'
			}
		});

		expect(body).toContain('Safe heading');
		expect(body).not.toContain('<iframe');
		expect(body).not.toContain('<form');
		expect(body).not.toContain('<button');
	});

	it('renders maths and leaves prices as text', () => {
		const { body } = render(ChatMarkdown, {
			props: { source: 'Binary search runs in $O(\\log n)$ time.\n\nIt costs $5 or $10.' }
		});

		expect(body).toContain('class="katex"');
		expect(body).toContain('It costs $5 or $10.');
	});

	it('highlights a code block that names its language and escapes its contents', () => {
		const { body } = render(ChatMarkdown, {
			props: { source: '```python\ndef area(r):\n    return "<b>" + str(r)\n```' }
		});

		expect(body).toContain('hljs-keyword');
		expect(body).not.toContain('<b>');
	});
});
