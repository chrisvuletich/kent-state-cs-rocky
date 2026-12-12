import { describe, expect, it } from 'vitest';
import {
	courseParamFromPathname,
	courseTabFromPathname,
	frameFromRouteId,
	frameFromPathname,
	appHref,
	buildAppUrl,
	isAccessibleRequestedFrame,
	parseConversationId,
	parseCourseId,
	resolveAppFrame,
	rootRedirectTarget
} from './appRoute';

describe('app route state', () => {
	it('uses an accessible requested frame ahead of the remembered frame', () => {
		expect(resolveAppFrame(new URLSearchParams('frame=courses'), 'account', false)).toBe('courses');
	});

	it('uses documentation as an intentional Help deep link', () => {
		expect(
			resolveAppFrame(new URLSearchParams('frame=dashboard&doc=intro'), 'account', false)
		).toBe('help');
	});

	it('uses the remembered frame only when the URL has no frame', () => {
		expect(resolveAppFrame(new URLSearchParams(), 'account', false)).toBe('account');
		expect(resolveAppFrame(new URLSearchParams('frame=unknown'), 'account', false)).toBe(
			'dashboard'
		);
	});

	it('does not expose administrator frames to students', () => {
		expect(resolveAppFrame(new URLSearchParams('frame=audit'), 'courses', false)).toBe('dashboard');
		expect(isAccessibleRequestedFrame('audit', false)).toBe(false);
		expect(isAccessibleRequestedFrame('audit', true)).toBe(true);
	});

	it('builds a course deep link and removes stale frame-specific state', () => {
		const current = new URL(
			'https://rocky.example/?frame=analytics&range=30d&request=req-1&doc=intro&conversation=old'
		);
		const url = buildAppUrl(current, { frame: 'courses', courseId: 42 });

		expect(url.pathname).toBe('/courses/42');
		expect(url.searchParams.has('frame')).toBe(false);
		expect(url.searchParams.has('course')).toBe(false);
		expect(url.searchParams.has('range')).toBe(false);
		expect(url.searchParams.has('request')).toBe(false);
		expect(url.searchParams.has('doc')).toBe(false);
		expect(url.searchParams.has('conversation')).toBe(false);
	});

	it('builds bounded chat and documentation links', () => {
		expect(
			appHref(new URL('https://rocky.example/?frame=dashboard'), {
				frame: 'chat',
				conversationId: ' conversation-7 '
			})
		).toBe('/chat?conversation=conversation-7');
		expect(
			appHref(new URL('https://rocky.example/?frame=dashboard'), {
				frame: 'help',
				documentId: 'intro'
			})
		).toBe('/help?doc=intro');
	});

	it('reads the screen and course from a path', () => {
		expect(frameFromPathname('/chat')).toBe('chat');
		expect(frameFromPathname('/courses/42')).toBe('courses');
		expect(frameFromPathname('/login')).toBeNull();
		expect(frameFromPathname('/')).toBeNull();
		expect(courseParamFromPathname('/courses/42')).toBe('42');
		expect(courseParamFromPathname('/courses')).toBeNull();
		expect(courseParamFromPathname('/chat/42')).toBeNull();
	});

	it('builds and reads course tab paths', () => {
		const here = new URL('https://rocky.example/courses/42');
		expect(appHref(here, { frame: 'courses', courseId: 42, courseTab: 'roster' })).toBe(
			'/courses/42/roster'
		);
		expect(appHref(here, { frame: 'courses', courseId: 42, courseTab: null })).toBe('/courses/42');
		expect(appHref(here, { frame: 'courses', courseId: 42, courseTab: '../x' })).toBe(
			'/courses/42'
		);
		expect(courseTabFromPathname('/courses/42/roster')).toBe('roster');
		expect(courseTabFromPathname('/courses/42')).toBeNull();
		expect(courseParamFromPathname('/courses/42/roster')).toBe('42');
		expect(frameFromRouteId('/(app)/courses/[[courseId]]/[[tab]]')).toBe('courses');
		expect(frameFromRouteId('/login')).toBeNull();
		expect(frameFromRouteId(null)).toBeNull();
	});

	it('sends "/" to the remembered page', () => {
		expect(rootRedirectTarget(new URL('https://rocky.example/'), 'chat', false)).toBe('/chat');
		expect(rootRedirectTarget(new URL('https://rocky.example/'), 'audit', false)).toBe(
			'/dashboard'
		);
	});

	it('turns links of the old ?frame= form into screen paths', () => {
		const target = (query: string, isAdmin = false) =>
			rootRedirectTarget(new URL(`https://rocky.example/?${query}`), 'dashboard', isAdmin);

		expect(target('frame=courses&course=42')).toBe('/courses/42');
		expect(target('course=42&frame=courses')).toBe('/courses/42');
		expect(target('frame=chat&conversation=c-7')).toBe('/chat?conversation=c-7');
		expect(target('frame=dashboard&doc=intro')).toBe('/help?doc=intro');
		expect(target('frame=analytics&range=7d&course=CS-44001', true)).toBe(
			'/analytics?course=CS-44001&range=7d'
		);
		expect(target('frame=audit&range=7d')).toBe('/dashboard');
		expect(target('frame=unknown')).toBe('/dashboard');
	});

	it('parses only safe positive course IDs and non-empty conversation IDs', () => {
		expect(parseCourseId('17')).toBe(17);
		expect(parseCourseId('0')).toBeNull();
		expect(parseCourseId('-1')).toBeNull();
		expect(parseCourseId('1.5')).toBeNull();
		expect(parseCourseId('not-a-course')).toBeNull();
		expect(parseConversationId(' conversation-8 ')).toBe('conversation-8');
		expect(parseConversationId('   ')).toBeNull();
	});
});
