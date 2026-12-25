import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { describe, expect, it, vi } from 'vitest';

const cache = 'ENABLE_BASE_MODELS_CACHE';
const direct = 'ENABLE_DIRECT_CONNECTIONS';

function panel(name: string) {
	const source = readFileSync(new URL(`./${name}.svelte`, import.meta.url), 'utf8');
	const component = parse(source);
	const switches: string[] = [];
	function visit(node: any) {
		if (node.name === 'Switch') {
			const state = node.attributes.find(
				(attr: any) => attr.type === 'Binding' && attr.name === 'state'
			);
			if (state?.expression.object?.name === 'connectionsConfig') {
				switches.push(state.expression.property.name);
			}
		}
		for (const child of node.children ?? []) visit(child);
		if (node.else) visit(node.else);
	}
	visit(component.html);

	const handler = component
		.instance!.content.body.flatMap((node: any) => node.declarations ?? [])
		.find((node: any) => node.id.name === 'updateConnectionsHandler').init;
	const save = new Function(
		'connectionsConfig',
		'localStorage',
		'setConnectionsConfig',
		`return (${source.slice(handler.start, handler.end)})();`
	);
	return { switches, save };
}

describe('admin connection switches', () => {
	it.each([
		['Connections', direct],
		['Models', cache]
	])('%s owns one independent switch', async (name, field) => {
		const { switches, save } = panel(name);
		expect(switches).toEqual([field]);
		// A different admin can change any other connection setting while this page is open.
		const snapshot = {
			[cache]: false,
			[direct]: false,
			ENABLE_TETHER: false,
			ENABLE_DIRECT_INTEGRATIONS: false,
			SHOW_FILES_ON_TERMINAL_SELECT: false,
			TERMINAL_PREVIEW_BASE_URL: ''
		};
		for (const enabled of [true, false]) {
			const post = vi.fn(async () => null);
			await save({ ...snapshot, [field]: enabled }, { token: 'test' }, post);
			expect(post).toHaveBeenCalledTimes(1);
			expect(post).toHaveBeenCalledWith('test', { [field]: enabled });
		}
	});
});
