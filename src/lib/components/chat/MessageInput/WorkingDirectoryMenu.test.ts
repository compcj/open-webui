import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';
import { machineIdOf } from '$lib/utils/machines';

// Run the component's mount callback with an empty draft and a simulated machine.
const source = readFileSync(new URL('./WorkingDirectoryMenu.svelte', import.meta.url), 'utf8');
const mount = parse(source).instance!.content.body.find(
	(node: any) => node.expression?.callee?.name === 'onMount'
) as any;
const callback = mount.expression.arguments[0];
const initialize = new Function(
	'machineIdOf',
	'data',
	'machineContext',
	`
    const target = {selector: 'selected'}, chatId = null, $selectedFolder = {data};
    let cwd, home, initialization;
    const disposed = false, getCwd = async () => ({home: '/home'}), refreshRecentFolders = () => {};
    (${source.slice(callback.start, callback.end)})();
    return cwd;
`
);

describe('working directory of a new chat', () => {
	it.each([
		[{ machine_id: 'selected' }, '/folder'],
		[{ terminal_id: 'selected' }, '/folder'],
		[{ machine_id: 'other', terminal_id: 'selected' }, ''],
		[{ machine_id: null, terminal_id: 'selected' }, ''],
		[{ machine_id: 'selected', working_directory: 10 }, '']
	] as const)('uses only a matching folder %o', (data, expected) => {
		expect(initialize(machineIdOf, { working_directory: '/folder', ...data }, null)).toBe(expected);
	});
	it('preserves an explicit draft directory', () => {
		expect(
			initialize(
				machineIdOf,
				{ machine_id: 'selected', working_directory: '/folder' },
				{ machineId: 'selected', currentDirectory: '/draft' }
			)
		).toBe('/draft');
	});
});
