import { describe, expect, it, vi } from 'vitest';
import {
	directMachineForRequest,
	preferredMachineId,
	restoreMachineId,
	selectMachine
} from './machines';

describe('browser machine selection', () => {
	it('migrates a personal terminal once, without reviving it after deselection', () => {
		const storage: Record<string, string> = { selectedTerminalId: 'https://mine.test' };
		const available = [{ url: 'https://mine.test' }];
		expect(restoreMachineId(storage, available)).toBe('https://mine.test');
		expect(storage).toEqual({ selectedMachineId: 'https://mine.test' });
		delete storage.selectedMachineId;
		expect(restoreMachineId(storage, available)).toBeNull();
	});

	it('checks personal ownership again after migration and when starting another chat', () => {
		const url = 'https://mine.test';
		const storage = { selectedTerminalId: url };
		expect(restoreMachineId(storage, [{ url }])).toBe(url);
		expect(restoreMachineId(storage, [{ url: 'https://another.test' }])).toBeNull();
		expect(preferredMachineId(storage, () => false)).toBeNull();
		expect(preferredMachineId(storage, (id) => id === url)).toBe(url);
		expect(storage).toEqual({ selectedMachineId: url });
	});

	it.each(['server', 'tether:pc'])('migrates an available managed machine by id %s', (id) => {
		const storage = { selectedTerminalId: id };
		expect(restoreMachineId(storage, [{ id, url: '/api/v1/machines/' + id }])).toBe(id);
		expect(storage).toEqual({ selectedMachineId: id });
	});

	it.each([
		{ legacy: 'https://previous-user.test', available: [{ url: 'https://mine.test' }] },
		{ legacy: 'https://disabled.test', available: [] },
		{ legacy: 'tether:missing', available: [{ id: 'server' }] },
		{
			legacy: '/api/v1/machines/server',
			available: [{ id: 'server', url: '/api/v1/machines/server' }]
		}
	])('never promotes an unavailable legacy selection $legacy', ({ legacy, available }) => {
		const storage = { selectedTerminalId: legacy };
		expect(restoreMachineId(storage, available)).toBeNull();
		expect(storage).toEqual({ selectedTerminalId: legacy });
	});

	it('discards a pending migration on explicit deselection', () => {
		const storage = { selectedTerminalId: 'offline' };
		vi.stubGlobal('localStorage', storage);
		try {
			selectMachine({ set: vi.fn() }, null, null);
			expect(restoreMachineId(storage, [{ id: 'offline' }])).toBeNull();
			expect(storage).toEqual({});
		} finally {
			vi.unstubAllGlobals();
		}
	});

	it.each(['server', ''])('prefers the current selection %j over the old one', (id) => {
		const storage = { selectedMachineId: id, selectedTerminalId: 'old' };
		expect(restoreMachineId(storage, [])).toBe(id || null);
		expect(storage).toEqual({ selectedMachineId: id });
	});
});

describe('directMachineForRequest', () => {
	const chosen = { url: 'https://mine.test', specs: ['list_files'] };
	const extra = { url: 'https://other.test', specs: ['run_command'] };
	const managed = { id: 'server', url: 'https://managed.test' };

	it('sends the selected personal machine only', () => {
		expect(directMachineForRequest([extra, chosen, managed], chosen.url)).toEqual([
			{ ...chosen, is_terminal: true }
		]);
		expect(chosen).not.toHaveProperty('is_terminal');
	});

	it.each([null, undefined, '', 'server', managed.url, 'tether:device', 'template:default'])(
		'never attaches unrelated personal credentials for %s',
		(selection) => {
			expect(directMachineForRequest([chosen, extra, managed], selection)).toEqual([]);
		}
	);
});
