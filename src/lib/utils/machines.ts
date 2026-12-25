import type { Writable } from 'svelte/store';
import { toast } from 'svelte-sonner';
import { updateChatById } from '$lib/apis/chats';
import { isSavedChatId } from '$lib/utils/chatId';

type BrowserPreferences = Record<string, string | undefined>;

// Offline managed machines keep their selection. Personal URLs must belong to this account.
export const preferredMachineId = (
	storage: BrowserPreferences,
	isAvailable: (id: string) => boolean
) => {
	const id = storage.selectedMachineId;
	if (!id || (/^https?:\/\//i.test(id) && !isAvailable(id))) return null;
	return id;
};

// A legacy browser preference can belong to a previous login. Only migrate an available machine.
export const restoreMachineId = (
	storage: BrowserPreferences,
	available: { id?: string; url?: string }[]
) => {
	const isAvailable = (id: string) =>
		available.some((machine) => (machine.id || machine.url) === id);
	const legacy = storage.selectedTerminalId;
	if (legacy !== undefined) {
		if (storage.selectedMachineId === undefined && legacy) {
			if (!isAvailable(legacy)) return null;
			storage.selectedMachineId = legacy;
		}
		delete storage.selectedTerminalId;
	}
	return preferredMachineId(storage, isAvailable);
};

// Select a chat's machine at once, saving it to the chat in the background.
export const selectMachine = (
	selectedMachineId: Pick<Writable<string | null>, 'set'>,
	id: string | null,
	chatId: string | null
) => {
	selectedMachineId.set(id);
	// New chats start on the last pick.
	delete localStorage.selectedTerminalId;
	if (id) localStorage.selectedMachineId = id;
	else delete localStorage.selectedMachineId;
	if (isSavedChatId(chatId))
		updateChatById(localStorage.token, chatId!, { machine_id: id, working_directory: '' }).catch(
			(error) => toast.error(String(error))
		);
};

// Machines were called terminals, and saved data and older servers can still use the old names.
// Write the new names and read both:
//   machine_id / machineId    ← terminal_id / terminalId
//   owned_by / skill source   'machine' ← 'terminal'
//   skill and tool ids        'machine:' ← 'terminal:'
//   settings machineFileDisplay, machinePreviewAllowSameOrigin ← terminal*
//   events 'machine:*' ← 'terminal:*'

type Dict = Record<string, any> | null | undefined;

/** A present current key wins, even when empty, so clearing a machine is not undone by a stale old key. */
export const machineIdOf = (data: Dict): string | undefined =>
	(data ? ('machine_id' in data ? data.machine_id : data.terminal_id) : undefined) || undefined;

export const metaMachineIdOf = (meta: Dict): string | undefined =>
	(meta ? ('machineId' in meta ? meta.machineId : meta.terminalId) : undefined) || undefined;

// A personal machine is selected by URL. Never send another connection's
// credentials or command definitions along with a managed machine request.
export const directMachineForRequest = <T extends { id?: string; url?: string }>(
	machines: T[],
	selected: string | null | undefined
) => {
	if (!selected || !(selected.startsWith('https://') || selected.startsWith('http://'))) return [];
	if (machines.some((server) => server.id === selected)) return [];
	const server = machines.find((server) => !server.id && server.url === selected);
	return server ? [{ ...server, is_terminal: true }] : [];
};

export const isMachine = (value: unknown): boolean => value === 'machine' || value === 'terminal';

export const isMachineRef = (id: unknown): id is string =>
	typeof id === 'string' && (id.startsWith('machine:') || id.startsWith('terminal:'));

/** Returns the object with a former terminalId moved onto machineId (saved panel tabs). */
export const normalizeMetaMachineId = <T extends Dict>(data: T): T => {
	if (data && 'terminalId' in data) {
		const { terminalId, ...rest } = data as Record<string, any>;
		return { machineId: terminalId, ...rest } as unknown as T;
	}
	return data;
};

/** Saved chat views name the selected machine selectedTerminalId. */
export const normalizeViewMachineId = <T extends Dict>(state: T): T => {
	if (state && 'selectedTerminalId' in state) {
		const { selectedTerminalId, ...rest } = state as Record<string, any>;
		return { selectedMachineId: selectedTerminalId, ...rest } as unknown as T;
	}
	return state;
};

/** Machine events were sent as terminal:*. Returns the event name without either prefix. */
export const machineEventName = (type: string): string | null =>
	isMachineRef(type) ? type.slice(type.indexOf(':') + 1) : null;
