import { writable } from 'svelte/store';

export type Toast = {
	id: number;
	message: string;
	/** Optional single action, for example "Undo". */
	actionLabel?: string;
	onAction?: () => void;
};

export type ToastOptions = Omit<Toast, 'id' | 'message'> & {
	/** Milliseconds before the toast leaves. Toasts with an action stay longer. */
	duration?: number;
};

const DEFAULT_DURATION = 5000;
const ACTION_DURATION = 8000;

let nextId = 1;
const timers = new Map<number, ReturnType<typeof setTimeout>>();

export const toasts = writable<Toast[]>([]);

export function dismissToast(id: number): void {
	const timer = timers.get(id);
	if (timer) clearTimeout(timer);
	timers.delete(id);
	toasts.update((list) => list.filter((toast) => toast.id !== id));
}

/** Queues a message. Several can show at once, so one never replaces another. */
export function showToast(message: string, options: ToastOptions = {}): number {
	const id = nextId++;
	const { duration, ...rest } = options;
	toasts.update((list) => [...list, { id, message, ...rest }]);
	const lifetime = duration ?? (rest.actionLabel ? ACTION_DURATION : DEFAULT_DURATION);
	timers.set(
		id,
		setTimeout(() => dismissToast(id), lifetime)
	);
	return id;
}
