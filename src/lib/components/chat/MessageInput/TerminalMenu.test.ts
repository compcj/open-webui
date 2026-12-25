import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { render } from 'svelte/server';
import { writable } from 'svelte/store';
import { ScriptTarget, transpileModule } from 'typescript';
import { describe, expect, it, vi } from 'vitest';
import MachineMenu from './MachineMenu.svelte';

vi.mock('$lib/stores', async () => {
	const { writable } = await import('svelte/store');
	return {
		config: writable({ features: { enable_direct_integrations: true, enable_tether: true } }),
		user: writable({ role: 'admin' }),
		settings: writable({ terminalServers: [{ url: 'https://mine.test', name: 'Laptop' }] }),
		machines: writable([
			{ id: 'server', name: 'Server' },
			{ id: 'tether:pc', name: 'PC' }
		])
	};
});
vi.mock('$lib/components/chat/context', () => ({
	getChatContext: () => ({ chatId: writable('chat'), temporary: writable(false) })
}));
vi.mock('$lib/apis/machines', () => ({
	templatesApi: async () => [],
	resolveMachineTarget: () => null
}));
vi.mock('$lib/apis', () => ({}));
vi.mock('$lib/components/common/ConfirmDialog.svelte', () => ({ default: () => {} }));
vi.mock('../UserMachinesModal.svelte', () => ({ default: () => {} }));
vi.mock('../MachineSystemInfoModal.svelte', () => ({ default: () => {} }));
vi.mock('../MachineFilesModal.svelte', () => ({ default: () => {} }));
vi.mock('../MachineSessionsModal.svelte', () => ({ default: () => {} }));
vi.mock('./WorkingDirectoryMenu.svelte', () => ({ default: () => {} }));
vi.mock('./MachineItemMenu.svelte', () => ({ default: () => {} }));

describe('machine menu', () => {
	it.each(['https://mine.test', 'server', 'tether:pc', 'missing'])(
		'renders one checked row for %s and one system settings button',
		(id) => {
			const html = render(MachineMenu, {
				props: { selectedMachineId: writable<string | null>(id), inMenu: true, tab: 'terminal' },
				context: new Map([['i18n', writable({ t: (key: string) => key })]])
			}).body;
			expect(html.match(/aria-checked="true"/g)).toHaveLength(1);
			expect(html.match(/aria-label="Settings"/g)).toHaveLength(1);
			expect(html.match(/Laptop/g)).toHaveLength(1);
			expect(html.includes('Unavailable terminal')).toBe(id === 'missing');
		}
	);
});

const source = readFileSync(new URL('./MachineMenu.svelte', import.meta.url), 'utf8');
type Declaration = { id: { name: string }; start: number; end: number };
const selectors = parse(source)
	.instance!.content.body.flatMap((node: any) => node.declarations ?? [])
	.filter((node: Declaration) => node.id.name === 'toggleMachine')
	.map((node: Declaration) => `const ${source.slice(node.start, node.end)};`)
	.join('\n');
const createMenu = new Function(
	'deps',
	transpileModule(
		`
	const { $config, $settings, window, showTabs, directTerminals } = deps;
	const settings = {set() {}}, refreshTerminalServersStore = async () => {};
	const closeMenu = () => {}, chatId = 'chat';
	let $selectedMachineId = null;
	const selectedMachineId = { set(value) { $selectedMachineId = value; } };
	const locked=false;const onSelect = value => selectedMachineId.set(value);
	${selectors}
	return { toggleMachine };
`,
		{ compilerOptions: { target: ScriptTarget.ES2022 } }
	).outputText
);

describe.each(['system', 'https://terminal.test'])('selection of %s', (id) => {
	it.each([
		[undefined, true, true, false],
		[false, true, true, false],
		[true, false, true, true],
		[true, true, false, false]
	])(
		'global %s, legacy %s, desktop %s opens the files tab %s',
		async (policy, legacy, desktop, opens) => {
			const showTabs = { set: vi.fn() };
			const menu = createMenu({
				$config: { features: { show_files_on_terminal_select: policy } },
				$settings: { showFilesOnTerminalSelect: legacy },
				directTerminals: id === 'system' ? [] : [{ url: id }],
				window: { matchMedia: () => ({ matches: desktop }) },
				showTabs
			});
			await menu.toggleMachine(id);
			expect(showTabs.set.mock.calls).toEqual(opens ? [['files']] : []);
			showTabs.set.mockClear();
			await menu.toggleMachine(id);
			expect(showTabs.set).not.toHaveBeenCalled();
		}
	);
});
