import { machineEventName } from '$lib/utils/machines';
import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { ScriptTarget, transpileModule } from 'typescript';
import { describe, expect, it, vi } from 'vitest';
import * as contextCompaction from '$lib/utils/context-compaction';

// Exercise the real socket handler without starting services or the editor.
const source = readFileSync(new URL('./Chat.svelte', import.meta.url), 'utf8');
const names = new Set([
	'chatEventHandler',
	'applyChatEvent',
	'handleContextCompactionStatus',
	'clearContextCompaction'
]);
const script = parse(source).instance!.content.body;
const declarations = script
	.flatMap((node: any) => node.declarations ?? [])
	.filter((node: any) => names.has(node.id?.name))
	.map((node: any) => `const ${source.slice(node.start, node.end)};`)
	.join('\n');

it('shows a saved chat before usage resolves and refreshes once per load, including same-branch reloads', async () => {
	const functions = script
		.flatMap((node: any) => node.declarations ?? [])
		.filter((node: any) =>
			['loadChat', 'refreshContextUsage', 'startChatLoad'].includes(node.id?.name)
		)
		.map((node: any) => `const ${source.slice(node.start, node.end)};`)
		.join('\n');
	const reactive = script.find(
		(node: any) =>
			node.type === 'LabeledStatement' &&
			source.slice(node.start, node.end).includes('contextUsageRequestKey')
	)!;
	const body = `
		const noop = () => {}, tabbed = false, embeddedDraft = null, $mobile = true;
		const $user = { id: 'owner' }, $models = [{ id: 'model', direct: true }], $machines = [];
		const $temporaryChat = false, $selectedMachineId = null, temporaryController = {};
		const chatIdProp = 'saved', $chatId = 'saved', chatId = { set: noop }, chatTitle = chatId;
		const localStorage = {}, sessionStorage = { getItem: noop }, selectedMachineId = chatId;
		const $config = {}, machineIdOf = noop, getAgentEnvironment = noop, canFinish = () => false;
		const cachedChats = new Map(), $pendingChatRequest = null, messageStreams = {}, drainStreamQueues = noop;
		const noteChatDebug = noop, sanitizeHistory = noop, seedReasoningEffortFromLastUsed = noop;
		const processNextInQueue = noop, restoreChatInput = noop, getChatInputKey = noop, setDefaults = noop;
		const updateLastReadAt = noop, parentChatId = null, actorChatPreferences = () => ({ params: {}, legacyReasoning: {} });
		const getChatById = async () => ({ id: 'saved', user_id: 'owner', chat: {
			models: ['model'], history: { currentId: 'leaf', messages: { leaf: { role: 'assistant', done: true } } }
		} });
		let history = { messages: {}, currentId: null }, loading = true, chatLoadController = new AbortController();
		let contextUsageRequestKey = '', contextUsageRequestVersion = 0, serverContextUsage;
		let contextUsageModelId = 'model', contextCompactionMode = 'v2', contextCompactionEnabled = true;
		let chat, params, machineContext, selectedModels, chatVariables, branchPointMessageId;
		let reasoningEffortByModel, chatFiles, chatTodos, autoScroll, runIds, cachedHistory;
		const tick = async () => { ${source.slice(reactive.start, reactive.end)} };
		${functions}
		const replaceCachedCopy = async () => loadChat(chatLoadController.signal, await getChatById());
		return { loadChat, replaceCachedCopy, loading: () => loading, usage: () => serverContextUsage };
	`;
	const pending: ((usage: any) => void)[] = [];
	const query = vi.fn((...args: any[]) => new Promise((resolve) => pending.push(resolve)));
	const chat = new Function(
		'getChatContextUsage',
		transpileModule(body, { compilerOptions: { target: ScriptTarget.ES2022 } }).outputText
	)(query);
	const first = chat.loadChat();
	await vi.waitFor(() => expect(query).toHaveBeenCalled());
	expect(chat.loading()).toBe(false);
	expect(query).toHaveBeenCalledTimes(1);
	expect(query.mock.calls[0].slice(1, 5)).toEqual([
		'saved',
		'model',
		'leaf',
		{ id: 'model', direct: true }
	]);
	await first;
	await chat.replaceCachedCopy();
	expect(query).toHaveBeenCalledTimes(1);
	await chat.loadChat();
	expect(query).toHaveBeenCalledTimes(2);
	expect(query.mock.calls[0][5].aborted).toBe(true);
	pending[1]({ tokens: 20 });
	await vi.waitFor(() => expect(chat.usage()).toEqual({ tokens: 20 }));
	pending[0]({ tokens: 500 });
	await Promise.all(query.mock.results.map((result) => result.value));
	expect(chat.usage()).toEqual({ tokens: 20 });
});

const createChat = () => {
	const toast = { loading: vi.fn(() => 'toast'), success: vi.fn(), error: vi.fn() };
	const body = `
		const { toast,machineEventName, mergeCompactionStatus, isVisibleToolResultStatus } = dependencies;
		const isTemporaryContextRpc = () => false, isTemporaryChatId = id => id?.startsWith("temporary:");
  const tabbed = false, autoScrollToBottom = () => {}; const temporaryController = { identity: null, capture: () => () => true, disconnect: () => {} };
  const console = { log: () => {} };
		const tick = async () => {};
		const bridge = null;
		const $i18n = { t: text => text };
		const $chatId = 'chat';
		let $contextCompactions = {}; const contextCompactions = { set: value => $contextCompactions = value };
		let contextUsageModelId = 'model', contextCompactionMode = 'v2';
		let contextUsageRequestVersion = 0, serverContextUsage = null;
		let history = { currentId: 'reply', messages: {
			reply: { model: 'model', content: '', statusHistory: [] },
			sibling: { model: 'other', content: '', statusHistory: [] }
		} };
		${declarations}
		return { event: chatEventHandler, history, usage: () => serverContextUsage, labels: () => $contextCompactions };
	`;
	return {
		toast,
		...new Function(
			'dependencies',
			transpileModule(body, {
				compilerOptions: { target: ScriptTarget.ES2022 }
			}).outputText
		)({ toast, machineEventName, ...contextCompaction })
	};
};
const status = (done = false, extra = {}) => ({
	mode: 'v2',
	model: 'model',
	action: 'context_compaction',
	done,
	description: done ? 'Context compacted' : 'Compacting context',
	tokens: done ? 20000 : 90000,
	threshold: 90000,
	context_window: 100000,
	...extra
});
const event = (data: any, message_id = 'reply', chat_id = 'chat') => ({
	chat_id,
	message_id,
	data: { type: 'context_compaction', data }
});

describe('compaction lifecycle in chat', () => {
	it('adds start and completion to the response status history without changing its content', async () => {
		const chat = createChat();
		await chat.event(event(status()));
		await chat.event(event(status(true)));
		expect(chat.history.messages.reply.statusHistory).toEqual([status(), status(true)]);
		expect(chat.history.messages.reply.content).toBe('');
		expect(chat.usage()).toMatchObject({ context_window: 100000, threshold: 90000 });
	});
	it('records failures even when the start event was missed', async () => {
		const chat = createChat();
		const failure = status(true, { error: true, description: 'Summary timed out' });
		await chat.event(event(failure));
		expect(chat.history.messages.reply.statusHistory).toEqual([failure]);
	});
	it('labels a failed reply but not one that continues with shortened history', async () => {
		const chat = createChat();
		await chat.event(event(status()));
		expect(chat.labels()).toEqual({ reply: 'in_progress' });
		await chat.event(event(status(true, { error: true })));
		expect(chat.labels()).toEqual({ reply: { error: 'Context compaction failed' } });
		const shortened = status(true, { error: true, shortened: true });
		await chat.event(event(shortened));
		expect(chat.labels()).toEqual({});
		expect(chat.history.messages.reply.statusHistory.at(-1)).toEqual(shortened);
	});
	it('keeps another model branch status on that branch and rejects its usage', async () => {
		const chat = createChat();
		const sibling = status(true, { model: 'other' });
		await chat.event(event(sibling, 'sibling'));
		expect(chat.history.messages.sibling.statusHistory).toEqual([sibling]);
		expect(chat.history.messages.reply.statusHistory).toEqual([]);
		expect(chat.usage()).toBeNull();
	});
	it('ignores events from another chat', async () => {
		const chat = createChat();
		await chat.event(event(status(), 'reply', 'another-chat'));
		expect(chat.history.messages.reply.statusHistory).toEqual([]);
		expect(chat.toast.loading).not.toHaveBeenCalled();
	});
});

describe('tool result status lifecycle', () => {
	it('stores backend tool projection metadata without altering response content or usage', async () => {
		const chat = createChat();
		const data = {
			action: 'tool_result_compaction',
			mode: 'v2',
			model: 'model',
			done: true,
			method: 'excerpt',
			result_id: 'raw',
			branch_id: 'reply',
			original_tokens: 40000,
			processed_tokens: 10000
		};
		await chat.event({
			chat_id: 'chat',
			message_id: 'reply',
			data: { type: 'tool_result_compaction', data }
		});
		expect(chat.history.messages.reply.statusHistory).toEqual([data]);
		expect(chat.history.messages.reply.content).toBe('');
		expect(chat.usage()).toBeNull();
	});
});

describe('tool notification identity', () => {
	const toolEvent = (data: any) => ({
		chat_id: 'chat',
		message_id: 'reply',
		data: { type: 'tool_result_compaction', data: { action: 'tool_result_compaction', ...data } }
	});
	it('updates one operation and does not regress completion on a delayed progress event', async () => {
		const chat = createChat();
		const start = {
			source_message_id: 'reply',
			operation_id: 'operation',
			method: 'summary',
			done: false
		};
		const done = { ...start, done: true, processed_tokens: 200 };
		for (const data of [start, done, done, start]) await chat.event(toolEvent(data));
		expect(chat.history.messages.reply.statusHistory).toEqual([
			{ action: 'tool_result_compaction', ...done }
		]);
	});
	it('does not add original/read/cached or another reply statuses to this response', async () => {
		const chat = createChat();
		for (const data of [
			{ method: 'original', done: true },
			{ method: 'read', done: true },
			{ method: 'summary', done: true, reused: true },
			{ method: 'summary', done: true, source_message_id: 'older' }
		])
			await chat.event(toolEvent(data));
		expect(chat.history.messages.reply.statusHistory).toEqual([]);
	});
});

describe('tool preparation cancellation', () => {
	it('closes the same operation and ignores replay accounting as a new conversation notice', async () => {
		const chat = createChat();
		const start = {
			action: 'tool_result_compaction',
			source_message_id: 'reply',
			operation_id: 'prepare',
			done: false
		};
		for (const data of [start, { ...start, done: true, error: true, cancelled: true }])
			await chat.event({
				chat_id: 'chat',
				message_id: 'reply',
				data: { type: 'tool_result_compaction', data }
			});
		expect(chat.history.messages.reply.statusHistory).toEqual([
			{ ...start, done: true, error: true, cancelled: true }
		]);
		await chat.event({
			chat_id: 'chat',
			message_id: 'reply',
			data: {
				type: 'context_usage',
				data: {
					mode: 'v2',
					model: 'model',
					tokens: 80000,
					last_tool_batch: {
						source_message_id: 'earlier',
						recorded_at: 1728000000000000000,
						original_tokens: 19000,
						processed_tokens: 10000
					}
				}
			}
		});
		expect(chat.history.messages.reply.statusHistory).toHaveLength(1);
		expect(chat.usage().last_tool_batch.recorded_at).toBe(1728000000000000000);
	});
});
