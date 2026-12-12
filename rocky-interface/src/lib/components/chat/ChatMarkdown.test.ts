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

	it.each(['So we get $$x = 1$$ which holds.', '- Item: $$a^2$$', 'Then \\[ a+b \\] follows.'])(
		'renders display maths written inside a line: %s',
		(source) => {
			const { body } = render(ChatMarkdown, { props: { source } });

			expect(body).toContain('katex-display');
			expect(body).not.toContain('$$');
		}
	);

	it.each([
		'The fee is 5$ and 10$.',
		'5$ and 10$ are the two prices.',
		'Use $PATH and $HOME here.'
	])('leaves dollar signs that are not maths as text: %s', (source) => {
		const { body } = render(ChatMarkdown, { props: { source } });

		expect(body).not.toContain('class="katex"');
	});

	it('highlights a code block that names its language and escapes its contents', () => {
		const { body } = render(ChatMarkdown, {
			props: { source: '```python\ndef area(r):\n    return "<b>" + str(r)\n```' }
		});

		expect(body).toContain('hljs-keyword');
		expect(body).not.toContain('<b>');
	});
});
