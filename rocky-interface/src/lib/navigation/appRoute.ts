import { canAccessFrame, isFrameName, type FrameName } from '$lib/types/frame';

export type AppDestination = {
	frame: FrameName;
	courseId?: number | null;
	/** A course tab's URL name, such as "roster". Omit for the course's first tab. */
	courseTab?: string | null;
	conversationId?: string | null;
	documentId?: string | null;
};

export const appFrameQueryKeys: Record<FrameName, readonly string[]> = {
	dashboard: [],
	analytics: [
		'range',
		'dimension',
		'user',
		'course',
		'key',
		'model',
		'operation',
		'outcome',
		'source',
		'error_type',
		'review',
		'request'
	],
	users: [],
	courses: [],
	admin: [],
	audit: [],
	'api-keys': [],
	account: [],
	chat: ['conversation'],
	help: ['doc']
};

const frameSpecificQueryKeys = new Set(Object.values(appFrameQueryKeys).flat());

function trimmed(value: string | null | undefined, maximum = 256): string {
	return (value || '').trim().slice(0, maximum);
}

export function resolveAppFrame(
	params: URLSearchParams,
	rememberedFrame: FrameName,
	isAdmin: boolean
): FrameName {
	if (trimmed(params.get('doc'))) {
		return 'help';
	}

	const requestedFrame = params.get('frame');
	if (requestedFrame === null) {
		return canAccessFrame(rememberedFrame, isAdmin) ? rememberedFrame : 'dashboard';
	}

	const normalizedFrame = requestedFrame.trim().toLowerCase();
	if (isFrameName(normalizedFrame) && canAccessFrame(normalizedFrame, isAdmin)) {
		return normalizedFrame;
	}

	return 'dashboard';
}

export function isAccessibleRequestedFrame(value: string | null, isAdmin: boolean): boolean {
	if (value === null) return true;
	const normalizedFrame = value.trim().toLowerCase();
	return isFrameName(normalizedFrame) && canAccessFrame(normalizedFrame, isAdmin);
}

/** Each screen has its own path: /chat, /courses/42, /courses/42/roster, /help?doc=intro. */
export function appPath(
	frame: FrameName,
	courseId?: number | null,
	courseTab?: string | null
): string {
	if (frame === 'courses' && Number.isSafeInteger(courseId) && (courseId ?? 0) > 0) {
		const tab = /^[a-z][a-z-]{0,31}$/.test(courseTab ?? '') ? `/${courseTab}` : '';
		return `/courses/${courseId}${tab}`;
	}
	return `/${frame}`;
}

export function frameFromPathname(pathname: string): FrameName | null {
	const segment = pathname.split('/')[1] ?? '';
	return isFrameName(segment) ? segment : null;
}

/** The raw course segment of /courses/<id>, or null when the path names no course. */
export function courseParamFromPathname(pathname: string): string | null {
	const [, frame, course] = pathname.split('/');
	if (frame !== 'courses' || !course) return null;
	try {
		return decodeURIComponent(course);
	} catch {
		return course;
	}
}

/** The tab segment of /courses/<id>/<tab>, or null when the path names no tab. */
export function courseTabFromPathname(pathname: string): string | null {
	const [, frame, , tab] = pathname.split('/');
	return frame === 'courses' && tab ? tab.toLowerCase() : null;
}

/** The screen a route belongs to, from its id: "/(app)/courses/[[courseId]]" is "courses". */
export function frameFromRouteId(routeId: string | null): FrameName | null {
	const segment = routeId?.split('/')[2] ?? '';
	return isFrameName(segment) ? segment : null;
}

export function buildAppUrl(current: Pick<URL, 'href'>, destination: AppDestination): URL {
	const url = new URL(current.href);
	url.pathname = appPath(destination.frame, destination.courseId, destination.courseTab);
	url.hash = '';

	for (const key of frameSpecificQueryKeys) {
		url.searchParams.delete(key);
	}
	url.searchParams.delete('frame');

	if (destination.frame === 'chat') {
		const conversationId = trimmed(destination.conversationId);
		if (conversationId) url.searchParams.set('conversation', conversationId);
	}

	if (destination.frame === 'help') {
		const documentId = trimmed(destination.documentId, 128);
		if (documentId) url.searchParams.set('doc', documentId);
	}

	url.searchParams.sort();
	return url;
}

/**
 * Where a request for "/" should go. Links from before each screen had its own
 * path look like /?frame=courses&course=42; they keep working through this.
 */
export function rootRedirectTarget(
	current: Pick<URL, 'href'>,
	rememberedFrame: FrameName,
	isAdmin: boolean
): string {
	const url = new URL(current.href);
	const params = url.searchParams;
	const frame = resolveAppFrame(params, rememberedFrame, isAdmin);
	const requested = (params.get('frame') || '').trim().toLowerCase();
	// A frame the person asked for but may not open sends them to the default page with nothing carried over.
	const carriesState = Boolean(trimmed(params.get('doc'))) || requested === frame;

	const target = new URL(url.href);
	target.hash = '';
	target.search = '';
	target.pathname = appPath(frame);
	if (!carriesState) return target.pathname;

	const allowedKeys = new Set(appFrameQueryKeys[frame]);
	for (const [key, value] of params) {
		if (frame === 'courses' && key === 'course') {
			const courseId = trimmed(value, 32);
			if (courseId) target.pathname = `/courses/${encodeURIComponent(courseId)}`;
		} else if (allowedKeys.has(key)) {
			target.searchParams.set(key, value);
		}
	}
	target.searchParams.sort();
	return `${target.pathname}${target.search}`;
}

export function appHref(current: Pick<URL, 'href'>, destination: AppDestination): string {
	const url = buildAppUrl(current, destination);
	return `${url.pathname}${url.search}`;
}

export function parseCourseId(value: string | null): number | null {
	const normalized = trimmed(value, 32);
	if (!/^[1-9]\d*$/.test(normalized)) return null;
	const courseId = Number(normalized);
	return Number.isSafeInteger(courseId) ? courseId : null;
}

export function parseConversationId(value: string | null): string | null {
	return trimmed(value) || null;
}
