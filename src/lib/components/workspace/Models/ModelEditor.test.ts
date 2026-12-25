import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { describe, expect, it } from 'vitest';

const source = readFileSync(new URL('./ModelEditor.svelte', import.meta.url), 'utf8');
const template = parse(source).html;

// Include every enclosing condition so nesting a picker under Filters changes the result.
function editorControls(functions: string[], overrides = {}) {
	const state = {
		loaded: true,
		edit: true,
		preset: false,
		model: { id: 'example' },
		$functions: functions.map((type) => ({ type })),
		$config: { features: { enable_subagents: true } },
		capabilities: { builtin_tools: true },
		builtinTools: {},
		$visibleControls: { 'model_editor.tools.subagents': true },
		...overrides
	};
	const controls: string[] = [];
	function visit(node: any, conditions: string[] = []) {
		if (node.type === 'IfBlock') {
			conditions = [...conditions, source.slice(node.expression.start, node.expression.end)];
		}
		if (node.type === 'InlineComponent') {
			const id = node.attributes.find((attr: any) => attr.name === 'id')?.value?.[0]?.data;
			const key = id ?? node.name;
			if (
				[
					'Capabilities',
					'workspace-base-model',
					'model-subagents',
					'ActionsSelector',
					'FiltersSelector'
				].includes(key)
			) {
				const visible = conditions.every((condition) =>
					new Function(...Object.keys(state), `return (${condition})`)(...Object.values(state))
				);
				if (visible) {
					controls.push(key);
					for (const attr of node.attributes) {
						if (attr.type === 'Binding')
							controls.push(`${key}.${attr.expression.name ?? attr.expression.property.name}`);
					}
				}
			}
		}
		for (const child of node.children ?? []) visit(child, conditions);
	}
	visit(template);
	return controls;
}

describe('model editor controls', () => {
	it.each([true, false])('only custom presets select one base model (edit=%s)', (edit) => {
		const controls = editorControls([], { edit, preset: true });
		expect(controls.filter((key) => key === 'workspace-base-model')).toHaveLength(1);
		expect(controls).toContain('workspace-base-model.base_model_id');
		expect(editorControls([], { edit })).not.toContain('workspace-base-model');
	});

	it.each([[], ['filter'], ['action'], ['filter', 'action']].map((functions) => ({ functions })))(
		'binds defaults and shows one sub-agent picker with $functions',
		({ functions }) => {
			const controls = editorControls(functions);
			expect(controls.filter((key) => key === 'model-subagents')).toHaveLength(1);
			expect(controls).toContain('Capabilities.capabilities');
			expect(controls).toContain('Capabilities.defaultFeatureIds');
			expect(controls).toContain('Capabilities.builtinTools');
			expect(controls.includes('ActionsSelector.actionIds')).toBe(functions.includes('action'));
			expect(controls.includes('FiltersSelector.filterIds')).toBe(functions.includes('filter'));
		}
	);

	it.each([
		['server setting', { $config: { features: { enable_subagents: false } } }],
		['model capability', { capabilities: { builtin_tools: false } }],
		['built-in tool', { builtinTools: { subagents: false } }],
		['control visibility', { $visibleControls: { 'model_editor.tools.subagents': false } }]
	] as const)('respects the %s even with filters installed', (_, overrides) => {
		expect(editorControls(['filter'], overrides)).not.toContain('model-subagents');
	});
});
