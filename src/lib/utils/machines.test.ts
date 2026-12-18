import { describe, expect, it } from 'vitest';
import { directMachineForRequest } from './machines';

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
