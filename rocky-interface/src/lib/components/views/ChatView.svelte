<script lang="ts">
	import '$lib/styles/routes/views/chat.css';
	import { afterNavigate, goto } from '$app/navigation';
	import { routePage } from '$lib/stores/routePage';
	import { onDestroy, onMount, tick } from 'svelte';
	import ChatComposer from '$lib/components/chat/ChatComposer.svelte';
	import ChatHeader from '$lib/components/chat/ChatHeader.svelte';
	import ChatHistoryPanel from '$lib/components/chat/ChatHistoryPanel.svelte';
	import ChatMessageList from '$lib/components/chat/ChatMessageList.svelte';
	import ChatStatusNotice from '$lib/components/chat/ChatStatusNotice.svelte';
	import ChatWelcome from '$lib/components/chat/ChatWelcome.svelte';
	import { conversationLabel } from '$lib/chat/conversations';
	import { historyImages, historyPage, readHistory } from '$lib/chat/history';
	import {
		chatExceptionFailure,
		chatHttpFailure,
		isAbortError,
		type ChatFailure
	} from '$lib/chat/errors';
	import { consumeRockyResponseStream, RockyResponseStreamError } from '$lib/chat/responseStream';
	import { ImageAttachmentError, prepareImageAttachments } from '$lib/chat/imageAttachments';
	import { buildAppUrl, parseConversationId } from '$lib/navigation/appRoute';
	import type {
		ChatAvailability,
		ChatConversation,
		ChatImage,
		ChatImageLimits,
		ChatMessage
	} from '$lib/types/chat';

	const page = routePage();

	let input = '';
	let images: ChatImage[] = [];
	let messages: ChatMessage[] = [];
	let conversationId = '';
	let conversations: ChatConversation[] = [];
	let loadingConversations = false;
	let loadingConversationId = '';
	let failedConversationId = '';
	let before: string | null = null;
	let loadingOlder = false;
	let loadingImagesId = '';
	let historyExtras = new AbortController();
	let listRequest: AbortController | null = null;
	let conversationListError = '';
	let sending = false;
	let exporting = false;
	let historyCollapsed = false;
	let errorMessage = '';
	let noticeTone: 'error' | 'info' = 'error';
	let failedMessage: ChatMessage | null = null;
	let availability: ChatAvailability = 'checking';
	let checkingAvailability = false;
	let messageList: ChatMessageList;
	let composer: ChatComposer;
	let isMobile = false;
	let conversationRequest: AbortController | null = null;
	let generationRequest: AbortController | null = null;
	let availabilityTimer: ReturnType<typeof setInterval> | null = null;
	let rateLimitTimer: ReturnType<typeof setTimeout> | null = null;
	let retryBlocked = false;
	let mobileMediaQuery: MediaQueryList | null = null;
	let streamScrollFrame: number | null = null;
	let imageInputEnabled = false;
	let imageLimits: ChatImageLimits | null = null;
	let addingImages = false;
	let conversationUrlSyncInFlight = '';
	let pendingConversationLocation: string | null | undefined;
	let chatCapabilitiesLoaded = false;
	let checkingChatCapabilities = false;

	$: targetId = loadingConversationId || failedConversationId || conversationId;
	$: switching = Boolean(loadingConversationId || failedConversationId);
	$: activeConversation = conversations.find(
		(conversation) => conversation.conversation_id === targetId
	);
	$: conversationTitle = activeConversation ? conversationLabel(activeConversation) : '';
	$: composerDisabled = switching || retryBlocked || availability === 'unavailable';
	$: composerDisabledReason = switching
		? 'Open a conversation first.'
		: retryBlocked
			? 'Please wait before trying again.'
			: availability === 'unavailable'
				? 'Rocky AI is temporarily unavailable. Check the service again before sending.'
				: '';

	async function syncConversationUrl(selectedConversationId: string): Promise<void> {
		const normalizedId = parseConversationId(selectedConversationId);
		if (
			!normalizedId ||
			parseConversationId($page.url.searchParams.get('conversation')) === normalizedId ||
			conversationUrlSyncInFlight === normalizedId
		) {
			return;
		}

		conversationUrlSyncInFlight = normalizedId;
		try {
			await goto(buildAppUrl($page.url, { frame: 'chat', conversationId: normalizedId }), {
				replace: true,
				reset: false
			});
		} finally {
			if (conversationUrlSyncInFlight === normalizedId) conversationUrlSyncInFlight = '';
		}
	}

	function setConversationId(nextConversationId: string, syncUrl = true): void {
		conversationId = parseConversationId(nextConversationId) || '';
		if (syncUrl && conversationId && pendingConversationLocation === undefined) {
			void syncConversationUrl(conversationId);
		}
	}

	function messageId(): string {
		return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random()}`;
	}

	function userFacingError(payload: unknown, fallback: string): string {
		if (payload && typeof payload === 'object' && 'error' in payload) {
			const error = (payload as { error?: unknown }).error;
			if (typeof error === 'string' && error.trim()) return error.trim();
			if (error && typeof error === 'object' && 'message' in error) {
				const message = (error as { message?: unknown }).message;
				if (typeof message === 'string' && message.trim()) return message.trim();
			}
		}
		return fallback;
	}

	function applyRetryCooldown(seconds: number | undefined) {
		if (!seconds) return;
		if (rateLimitTimer) clearTimeout(rateLimitTimer);
		retryBlocked = true;
		rateLimitTimer = setTimeout(() => {
			retryBlocked = false;
			rateLimitTimer = null;
		}, seconds * 1000);
	}

	function cancelStreamScroll() {
		if (streamScrollFrame !== null) cancelAnimationFrame(streamScrollFrame);
		streamScrollFrame = null;
	}

	async function checkAvailability(showChecking = false, forceRefresh = false) {
		if (checkingAvailability) return;
		const previousAvailability = availability;
		checkingAvailability = true;
		if (showChecking && availability !== 'unavailable') availability = 'checking';
		try {
			const healthUrl = forceRefresh ? '/api/server-health?refresh=1' : '/api/server-health';
			const response = await fetch(healthUrl, { cache: 'no-store' });
			const payload = await response.json().catch(() => null);
			const services = Array.isArray(payload?.services) ? payload.services : [];
			const requiredServices = ['granite', 'chat-api', 'ollama'];
			const nextAvailability =
				response.ok &&
				requiredServices.every((name) =>
					services.some(
						(service: { name?: string; ok?: boolean }) => service.name === name && service.ok
					)
				)
					? 'available'
					: 'unavailable';
			availability = nextAvailability;
			if (
				nextAvailability === 'available' &&
				(previousAvailability !== 'available' || !chatCapabilitiesLoaded)
			) {
				await loadChatCapabilities();
			}
		} catch {
			availability = 'unavailable';
		} finally {
			checkingAvailability = false;
		}
	}

	async function loadChatCapabilities() {
		if (checkingChatCapabilities) return;
		checkingChatCapabilities = true;
		try {
			const response = await fetch('/api/chat/capabilities', { cache: 'no-store' });
			const payload = await response.json().catch(() => null);
			const candidate = payload?.imageInput;
			if (!response.ok) {
				chatCapabilitiesLoaded = false;
				imageInputEnabled = false;
				imageLimits = null;
				return;
			}
			chatCapabilitiesLoaded = true;
			if (candidate?.enabled !== true || !candidate?.limits) {
				imageInputEnabled = false;
				imageLimits = null;
				return;
			}
			imageLimits = candidate.limits as ChatImageLimits;
			imageInputEnabled = true;
		} catch {
			chatCapabilitiesLoaded = false;
			imageInputEnabled = false;
			imageLimits = null;
		} finally {
			checkingChatCapabilities = false;
		}
	}

	async function addImages(files: File[]) {
		if (
			switching ||
			!imageInputEnabled ||
			!imageLimits ||
			sending ||
			addingImages ||
			files.length === 0
		)
			return;
		addingImages = true;
		errorMessage = '';
		noticeTone = 'error';
		try {
			const prepared = await prepareImageAttachments(files, images, imageLimits);
			images = [...images, ...prepared];
		} catch (error) {
			errorMessage =
				error instanceof ImageAttachmentError
					? error.message
					: 'Unable to prepare the selected image.';
		} finally {
			addingImages = false;
			await flushPendingConversationLocation();
		}
	}

	function removeImage(imageId: string) {
		if (sending || addingImages) return;
		images = images.filter((image) => image.id !== imageId);
	}

	async function sendMessage() {
		const userMessage = input;
		const userImages = images;
		if (
			(!userMessage.trim() && userImages.length === 0) ||
			sending ||
			addingImages ||
			composerDisabled ||
			loadingConversationId ||
			failedConversationId
		)
			return;
		let requestPersisted = false;
		let requestFailure: ChatFailure | null = null;
		let stoppedRequest = false;
		let stoppedNotice = '';
		let assistantMessageId = '';
		let requestId = '';
		const request = new AbortController();
		generationRequest = request;

		const optimisticMessage: ChatMessage = {
			id: messageId(),
			role: 'user',
			content: userMessage,
			createdAt: new Date().toISOString(),
			state: 'sending',
			images: userImages
		};

		messages = [...messages, optimisticMessage];
		input = '';
		images = [];
		errorMessage = '';
		noticeTone = 'error';
		failedMessage = null;
		sending = true;
		await composer?.resetHeight();
		await tick();
		messageList?.scrollToBottom('smooth');

		try {
			const response = await fetch('/api/chat', {
				method: 'POST',
				signal: request.signal,
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({
					message: userMessage,
					...(userImages.length
						? {
								images: userImages.map((image) => ({
									image_url: image.imageUrl,
									detail: 'auto'
								}))
							}
						: {}),
					...(conversationId ? { conversation_id: conversationId } : {})
				})
			});
			requestId =
				response.headers.get('x-request-id') || response.headers.get('x-rocky-request-id') || '';
			const responseConversationId = response.headers.get('x-rocky-conversation-id')?.trim();
			if (responseConversationId) setConversationId(responseConversationId);
			requestPersisted = response.headers.get('x-rocky-message-stored') === 'true';
			if (request.signal.aborted) {
				const abortError = new Error('The response was stopped.');
				abortError.name = 'AbortError';
				throw abortError;
			}
			if (!response.ok) {
				const data = await response.json().catch(() => null);
				if (typeof data?.conversation_id === 'string') setConversationId(data.conversation_id);
				requestPersisted = requestPersisted || data?.message_stored === true;
				if (conversationId) void loadConversations(false);
				requestFailure = chatHttpFailure(response.status, data, {
					retryAfter: response.headers.get('retry-after'),
					requestId
				});
				throw new Error(requestFailure.message);
			}
			const contentType = response.headers.get('content-type')?.toLowerCase() || '';
			if (!contentType.startsWith('text/event-stream')) {
				const data = await response.json().catch(() => null);
				if (
					data?.status === 'incomplete' &&
					data?.incomplete_details?.reason === 'max_output_tokens'
				) {
					if (typeof data.conversation_id === 'string') setConversationId(data.conversation_id);
					requestPersisted = requestPersisted || data.message_stored === true;
					if (typeof data.output_text === 'string' && data.output_text.trim()) {
						assistantMessageId = messageId();
						messages = [
							...messages,
							{
								id: assistantMessageId,
								role: 'assistant',
								content: data.output_text,
								createdAt: new Date().toISOString(),
								state: 'failed'
							}
						];
					}
					requestFailure = chatHttpFailure(
						200,
						{ error: { code: 'max_output_tokens' } },
						{ requestId }
					);
					void loadConversations(false);
					throw new Error(requestFailure.message);
				}
				if (typeof data?.output_text !== 'string' || !data.output_text.trim()) {
					requestFailure = chatHttpFailure(
						502,
						{
							error: {
								code: 'invalid_model_response',
								message: 'Rocky AI did not return a valid reply.'
							}
						},
						{ requestId }
					);
					throw new Error(requestFailure.message);
				}
				if (typeof data.conversation_id === 'string') setConversationId(data.conversation_id);
				requestPersisted = requestPersisted || data.message_stored === true;
				messages = messages.map((message) =>
					message.id === optimisticMessage.id
						? { ...message, state: 'sent', persisted: requestPersisted }
						: message
				);
				messages = [
					...messages,
					{
						id: messageId(),
						role: 'assistant',
						content: data.output_text,
						createdAt: new Date().toISOString(),
						state: 'sent'
					}
				];
				availability = 'available';
				void loadConversations(false);
				return;
			}

			const completed = await consumeRockyResponseStream(response, (outputText) => {
				if (!assistantMessageId && !outputText.trim()) return;
				const shouldFollow = messageList?.isNearBottom() ?? true;
				if (!assistantMessageId) {
					assistantMessageId = messageId();
					messages = [
						...messages,
						{
							id: assistantMessageId,
							role: 'assistant',
							content: outputText,
							createdAt: new Date().toISOString(),
							state: 'streaming'
						}
					];
				} else {
					messages = messages.map((message) =>
						message.id === assistantMessageId ? { ...message, content: outputText } : message
					);
				}
				if (shouldFollow && streamScrollFrame === null) {
					streamScrollFrame = requestAnimationFrame(async () => {
						streamScrollFrame = null;
						await tick();
						messageList?.scrollToBottom('auto');
					});
				}
			});
			if (request.signal.aborted) {
				const abortError = new Error('The response was stopped.');
				abortError.name = 'AbortError';
				throw abortError;
			}

			const completedConversationId = completed.response.conversation_id;
			if (typeof completedConversationId === 'string' && completedConversationId.trim()) {
				setConversationId(completedConversationId);
			}
			requestPersisted = requestPersisted || completed.response.message_stored === true;
			if (completed.response.status === 'incomplete') {
				requestFailure = chatHttpFailure(
					200,
					{ error: { code: 'max_output_tokens' } },
					{ requestId }
				);
				void loadConversations(false);
				throw new Error(requestFailure.message);
			}

			messages = messages.map((message) =>
				message.id === optimisticMessage.id
					? { ...message, state: 'sent', persisted: requestPersisted }
					: message.id === assistantMessageId
						? { ...message, content: completed.outputText, state: 'sent' }
						: message
			);

			availability = 'available';
			void loadConversations(false);
		} catch (error) {
			const caughtError =
				request.signal.aborted && !isAbortError(error)
					? Object.assign(new Error('The response was stopped.'), { name: 'AbortError' })
					: error;
			if (caughtError instanceof RockyResponseStreamError) {
				const status =
					caughtError.code === 'model_timeout'
						? 504
						: caughtError.code === 'model_busy' ||
							  caughtError.code === 'request_logging_unavailable'
							? 503
							: 502;
				requestFailure = chatHttpFailure(
					status,
					{ error: { code: caughtError.code, message: caughtError.message } },
					{ requestId }
				);
			}
			const failure = isAbortError(caughtError)
				? chatExceptionFailure(caughtError)
				: requestFailure || chatExceptionFailure(caughtError);
			if (failure.kind === 'stopped') {
				stoppedRequest = true;
				stoppedNotice = failure.message;
				messages = messages.filter(
					(message) => message.id !== optimisticMessage.id && message.id !== assistantMessageId
				);
				failedMessage = null;
				errorMessage = failure.message;
				noticeTone = 'info';
				return;
			}
			const failed = {
				...optimisticMessage,
				state: 'failed' as const,
				persisted: requestPersisted
			};
			messages = messages.map((message) =>
				message.id === optimisticMessage.id
					? failed
					: message.id === assistantMessageId
						? { ...message, state: 'failed' as const }
						: message
			);
			failedMessage = failed;
			errorMessage = failure.message;
			noticeTone = 'error';
			applyRetryCooldown(failure.retryAfterSeconds);
			if (failure.markUnavailable) availability = 'unavailable';
		} finally {
			if (generationRequest === request) {
				generationRequest = null;
				sending = false;
			}
			const shouldReconcileLocation = pendingConversationLocation !== undefined;
			if (stoppedRequest && !shouldReconcileLocation && !historyExtras.signal.aborted) {
				void loadConversations(false);
				const stoppedId = conversationId;
				if (stoppedId) await loadConversation(stoppedId, false);
				if (!errorMessage && conversationId === stoppedId && !loadingConversationId)
					errorMessage = stoppedNotice;
			}
			if (shouldReconcileLocation && !historyExtras.signal.aborted)
				await flushPendingConversationLocation();
			await tick();
			messageList?.scrollToBottom('smooth');
		}
	}

	function stopGeneration() {
		generationRequest?.abort();
		cancelStreamScroll();
	}

	async function loadImages(message: ChatMessage) {
		if (message.images?.length || !message.attachmentId) return true;
		if (loadingImagesId || switching) return false;
		const { signal } = historyExtras;
		loadingImagesId = message.id;
		try {
			const loaded = await historyImages(conversationId, message, signal);
			if (signal.aborted) return false;
			message.images = loaded;
			messages = [...messages];
			return true;
		} catch {
			if (!signal.aborted) {
				errorMessage = 'Unable to load the attached images. Please try again.';
				noticeTone = 'error';
			}
			return false;
		} finally {
			if (!signal.aborted) loadingImagesId = '';
		}
	}

	async function restoreFailedMessage() {
		const failed = failedMessage;
		if (!failed || sending || switching || !(await loadImages(failed))) return;
		if (failedMessage !== failed || sending || switching) return;
		if (!failed.persisted) messages = messages.filter((message) => message.id !== failed.id);
		failedMessage = null;
		errorMessage = '';
		noticeTone = 'error';
		input = failed.content;
		images = [...(failed.images || [])];
		await composer?.focus();
	}

	async function loadConversations(showLoading = true) {
		listRequest?.abort();
		const request = new AbortController();
		listRequest = request;
		if (showLoading) loadingConversations = true;
		conversationListError = '';
		try {
			const data = await readHistory('', request.signal);
			if (!Array.isArray(data?.conversations)) throw new Error('Unable to load conversations.');
			if (!request.signal.aborted) conversations = data.conversations;
		} catch (error) {
			if (!request.signal.aborted)
				conversationListError =
					error instanceof Error ? error.message : 'Unable to load conversations.';
		} finally {
			if (listRequest === request) loadingConversations = false;
		}
	}

	function retryConversations() {
		void loadConversations();
	}

	function cancelHistory() {
		conversationRequest?.abort();
		conversationRequest = null;
		historyExtras.abort();
		historyExtras = new AbortController();
		loadingImagesId = '';
		loadingOlder = false;
		loadingConversationId = '';
		failedConversationId = '';
	}

	async function loadOlder() {
		if (!before || loadingOlder || sending || switching) return;
		const { signal } = historyExtras;
		loadingOlder = true;
		try {
			const page = await historyPage(conversationId, before, signal);
			if (signal.aborted) return;
			const anchor = messageList?.firstMessageOffset();
			messages = [...page.messages, ...messages];
			before = page.before;
			await tick();
			if (!signal.aborted && anchor) messageList?.restoreOffset(anchor);
		} catch {
			if (!signal.aborted) {
				errorMessage = 'Unable to load older messages. Please try again.';
				noticeTone = 'error';
			}
		} finally {
			if (!signal.aborted) loadingOlder = false;
		}
	}

	async function loadConversation(selectedConversationId: string, offerFailedRetry = true) {
		if (!selectedConversationId || sending || addingImages) return;
		cancelHistory();
		const request = new AbortController();
		conversationRequest = request;
		errorMessage = '';
		noticeTone = 'error';
		loadingConversationId = selectedConversationId;
		if (isMobile) historyCollapsed = true;
		try {
			const page = await historyPage(selectedConversationId, null, request.signal);
			if (request.signal.aborted) return;
			images = [];
			setConversationId(selectedConversationId, false);
			messages = page.messages;
			before = page.before;
			failedMessage = offerFailedRetry
				? [...messages]
						.reverse()
						.find((message) => message.role === 'user' && message.state === 'failed') || null
				: null;
			loadingConversationId = '';
			await tick();
			if (!request.signal.aborted) messageList?.scrollToBottom('instant');
		} catch (error) {
			if (request.signal.aborted) return;
			failedConversationId = selectedConversationId;
			errorMessage = error instanceof Error ? error.message : 'Unable to load conversation.';
		} finally {
			if (conversationRequest === request) {
				conversationRequest = null;
				loadingConversationId = '';
			}
		}
	}

	async function resetConversation(focusComposer = true) {
		if (addingImages) return;
		cancelHistory();
		before = null;
		setConversationId('', false);
		messages = [];
		input = '';
		images = [];
		errorMessage = '';
		noticeTone = 'error';
		failedMessage = null;
		if (isMobile) historyCollapsed = true;
		await composer?.resetHeight();
		if (focusComposer) await composer?.focus();
	}

	async function newConversation() {
		if (sending || addingImages) return;
		await resetConversation(false);
		await goto(buildAppUrl($page.url, { frame: 'chat' }), { reset: false });
		await syncConversationFromLocation();
		if (!sending && !addingImages) await composer?.focus();
	}

	async function selectConversation(selectedConversationId: string) {
		const normalizedId = parseConversationId(selectedConversationId);
		if (!normalizedId || sending || addingImages) return;
		if (normalizedId === conversationId && !switching) {
			if (isMobile) historyCollapsed = true;
			return;
		}
		cancelHistory();
		loadingConversationId = normalizedId;
		if (parseConversationId($page.url.searchParams.get('conversation')) !== normalizedId) {
			await goto(buildAppUrl($page.url, { frame: 'chat', conversationId: normalizedId }), {
				reset: false
			});
		}
		if (loadingConversationId !== normalizedId) return;
		await syncConversationFromLocation();
	}

	async function reconcileConversationLocation(
		requestedConversationId: string | null
	): Promise<void> {
		if (sending || addingImages) {
			pendingConversationLocation = requestedConversationId;
			return;
		}
		pendingConversationLocation = undefined;
		const currentUrlConversationId = parseConversationId(
			new URLSearchParams(window.location.search).get('conversation')
		);
		if (currentUrlConversationId !== requestedConversationId) {
			await goto(
				buildAppUrl($page.url, {
					frame: 'chat',
					...(requestedConversationId ? { conversationId: requestedConversationId } : {})
				}),
				{ replace: true, reset: false }
			);
		}
		if (requestedConversationId) {
			if (requestedConversationId === conversationId && !failedConversationId) {
				// A -> B -> A must cancel B even though A is still in memory.
				cancelHistory();
				if (isMobile) historyCollapsed = true;
			} else {
				await loadConversation(requestedConversationId);
			}
			return;
		}

		if (conversationId || loadingConversationId || failedConversationId)
			await resetConversation(false);
	}

	async function syncConversationFromLocation(): Promise<void> {
		await reconcileConversationLocation(
			parseConversationId(new URLSearchParams(window.location.search).get('conversation'))
		);
	}

	async function flushPendingConversationLocation(): Promise<void> {
		if (pendingConversationLocation === undefined || sending || addingImages) return;
		const requestedConversationId = pendingConversationLocation;
		pendingConversationLocation = undefined;
		await reconcileConversationLocation(requestedConversationId);
	}

	function handleConversationPopState(): void {
		void syncConversationFromLocation();
	}

	// A link to /chat or to another conversation keeps this view mounted, so the
	// sidebar's "New chat" and "Chat" links must be followed here, not only on mount.
	afterNavigate((navigation) => {
		if (navigation.type === 'link') void syncConversationFromLocation();
	});

	async function selectStarterPrompt(prompt: string) {
		input = prompt;
		await composer?.focus();
	}

	async function exportConversation() {
		if (!conversationId || exporting || switching) return;
		const exportId = conversationId;
		exporting = true;
		errorMessage = '';
		noticeTone = 'error';
		try {
			const response = await fetch('/api/chat/export', {
				method: 'POST',
				signal: AbortSignal.timeout(60000),
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ conversation_id: conversationId, format: 'markdown' })
			});
			if (!response.ok) {
				const data = await response.json().catch(() => null);
				throw new Error(userFacingError(data, 'Export failed.'));
			}

			const blob = await response.blob();
			const url = URL.createObjectURL(blob);
			const link = document.createElement('a');
			link.href = url;
			link.download = `rocky-conversation-${exportId}.md`;
			document.body.appendChild(link);
			link.click();
			link.remove();
			URL.revokeObjectURL(url);
		} catch (error) {
			if (conversationId === exportId && !switching)
				errorMessage = error instanceof Error ? error.message : 'Unable to export conversation.';
		} finally {
			exporting = false;
		}
	}

	async function openHistory() {
		historyCollapsed = false;
	}

	function toggleHistory() {
		historyCollapsed = !historyCollapsed;
	}

	function handleVisibilityChange() {
		if (document.visibilityState === 'visible') void checkAvailability();
	}

	onMount(() => {
		mobileMediaQuery = window.matchMedia('(max-width: 900px)');
		const handleViewportChange = (event: MediaQueryListEvent) => {
			isMobile = event.matches;
			historyCollapsed = event.matches;
		};
		isMobile = mobileMediaQuery.matches;
		historyCollapsed = isMobile;
		mobileMediaQuery.addEventListener('change', handleViewportChange);
		void loadConversations();
		void syncConversationFromLocation();
		void checkAvailability(true);
		availabilityTimer = setInterval(() => void checkAvailability(), 30_000);
		document.addEventListener('visibilitychange', handleVisibilityChange);
		window.addEventListener('popstate', handleConversationPopState);

		return () => {
			mobileMediaQuery?.removeEventListener('change', handleViewportChange);
			document.removeEventListener('visibilitychange', handleVisibilityChange);
			window.removeEventListener('popstate', handleConversationPopState);
		};
	});

	onDestroy(() => {
		conversationRequest?.abort();
		listRequest?.abort();
		historyExtras.abort();
		generationRequest?.abort();
		cancelStreamScroll();
		if (availabilityTimer) clearInterval(availabilityTimer);
		if (rateLimitTimer) clearTimeout(rateLimitTimer);
	});
</script>

<div class:chat-layout-history-collapsed={historyCollapsed} class="chat-layout">
	<ChatHistoryPanel
		{conversations}
		activeConversationId={targetId}
		loading={loadingConversations}
		{loadingConversationId}
		busy={sending || addingImages}
		error={conversationListError}
		collapsed={historyCollapsed}
		onNewChat={newConversation}
		onSelectConversation={selectConversation}
		mobile={isMobile}
		onToggle={toggleHistory}
		onRetry={retryConversations}
	/>

	<section
		class="chat-workspace"
		aria-label="Chat workspace"
		data-focus-scope-allow
		inert={isMobile && !historyCollapsed}
		aria-hidden={isMobile && !historyCollapsed ? 'true' : undefined}
	>
		<ChatHeader
			{conversationTitle}
			{availability}
			canExport={Boolean(conversationId) && !switching}
			{exporting}
			onOpenHistory={openHistory}
			onExport={exportConversation}
			historyOpen={isMobile && !historyCollapsed}
		/>

		<div class="chat-content">
			{#if switching}
				<div class="chat-history-progress">
					{#if loadingConversationId}
						<p role="status">Loading conversation…</p>
					{:else}
						<p role="alert">{errorMessage}</p>
						<button type="button" onclick={() => loadConversation(failedConversationId)}
							>Retry</button
						>
						<button type="button" onclick={newConversation}>New chat</button>
					{/if}
				</div>
			{:else if messages.length === 0 && !sending}
				<ChatWelcome onSelectPrompt={selectStarterPrompt} />
			{:else}
				<ChatMessageList
					bind:this={messageList}
					{messages}
					{sending}
					hasOlder={Boolean(before)}
					{loadingOlder}
					{loadingImagesId}
					onLoadOlder={loadOlder}
					onLoadImages={loadImages}
				/>
			{/if}

			<div class="chat-bottom-region">
				{#if availability === 'unavailable'}
					<div class="chat-availability-notice" role="status" aria-live="polite">
						<p>
							<strong>Rocky AI is temporarily unavailable.</strong>
							Your draft stays here and can still be edited while the service recovers.
						</p>
						<button
							type="button"
							onclick={() => checkAvailability(false, true)}
							disabled={checkingAvailability}
						>
							{checkingAvailability ? 'Checking…' : 'Check again'}
						</button>
					</div>
				{/if}
				<ChatStatusNotice
					message={switching ? '' : errorMessage}
					tone={noticeTone}
					canRetry={Boolean(failedMessage) && !retryBlocked}
					onRetry={restoreFailedMessage}
					onDismiss={() => (errorMessage = '')}
				/>
				<ChatComposer
					bind:this={composer}
					bind:value={input}
					{images}
					imageInputEnabled={imageInputEnabled && !switching}
					{switching}
					{addingImages}
					maxImages={imageLimits?.maxImages || 0}
					{sending}
					disabled={composerDisabled}
					disabledReason={composerDisabledReason}
					onSend={sendMessage}
					onStop={stopGeneration}
					onAddImages={addImages}
					onRemoveImage={removeImage}
				/>
			</div>
		</div>
	</section>
</div>
