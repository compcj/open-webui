import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { ScriptTarget, transpileModule } from 'typescript';
import { describe, expect, it, vi } from 'vitest';
import { isValidToolBudgetPercent } from '$lib/utils/context-compaction';

const source = readFileSync(new URL('./Features.svelte', import.meta.url), 'utf8');
const names = new Set([
	'chatConfig',
	'taskConfig',
	'configuredParams',
	'toolSearchAlwaysLoaded',
	'defaultDecisionsPrompt',
	'defaultPermissionsPrompt',
	'toolSearchEmbeddingModel',
	'readChatConfigMetadata',
	'updateHandler',
	'saving'
]);
const component = parse(source);
const declarations = component
	.instance!.content.body.flatMap((node: any) => node.declarations ?? [])
	.filter((node: any) => names.has(node.id?.name))
	.map((node: any) => `let ${source.slice(node.start, node.end)};`)
	.join('\n');
const createForm = (initial = {}) => {
	const updateChatConfig = vi.fn(async (_token, config) => ({ ...config }));
	const body = `
        const { updateChatConfig, isValidToolBudgetPercent, initial } = dependencies;
        const settings = {}, tick = async () => {}; let savedConfig;
        let visibility = {}; const setInterfaceVisibility = async () => ({});
        const adminConfig = {}, updateAdminConfig = async () => ({}), getBackendConfig = async () => ({}), config = {set: () => {}};
        const localStorage = { token: 'synthetic' }, $i18n = { t: text => text };
        const appConfig = { update: () => {} };
        const toast = { error: text => { throw new Error(text); } }, saveHandler = () => {};
        ${declarations}
        chatConfig = {TOOL_SEARCH_ALWAYS_LOADED:[], ...initial};
 readChatConfigMetadata();
 return { config: chatConfig, save: updateHandler };
    `;
	return {
		updateChatConfig,
		...new Function(
			'dependencies',
			transpileModule(body, {
				compilerOptions: { target: ScriptTarget.ES2022 }
			}).outputText
		)({ updateChatConfig, isValidToolBudgetPercent, initial })
	};
};

describe('admin summary output percentage', () => {
	it('defaults to five percent and saves both percentage and absolute configuration', async () => {
		const form = createForm();
		expect(form.config.CONTEXT_COMPACTION_V2_SUMMARY_OUTPUT_PERCENT).toBe(5);
		form.config.CONTEXT_COMPACTION_V2_SUMMARY_OUTPUT_PERCENT = 8;
		form.config.CONTEXT_COMPACTION_V2_MAX_OUTPUT_TOKENS = 9000;
		await form.save();
		expect(form.updateChatConfig.mock.calls[0][1]).toMatchObject({
			CONTEXT_COMPACTION_V2_SUMMARY_OUTPUT_PERCENT: 8,
			CONTEXT_COMPACTION_V2_MAX_OUTPUT_TOKENS: 9000
		});
	});
	it.each([0, 101, 1.5, null, true])(
		'rejects invalid percentage %s before saving',
		async (value) => {
			const form = createForm();
			form.config.CONTEXT_COMPACTION_V2_SUMMARY_OUTPUT_PERCENT = value;
			await expect(form.save()).rejects.toThrow(
				'Summary output percentage must be an integer between 1 and 100.'
			);
			expect(form.updateChatConfig).not.toHaveBeenCalled();
		}
	);
});

describe('Native Agent Auto review', () => {
	it('offers both reviewers when automatic tool permissions are enabled', () => {
		const choices: string[][] = [];
		function visit(node: any, auto = false) {
			if (
				node.type === 'IfBlock' &&
				node.expression.property?.name === 'ENABLE_TOOL_PERMISSIONS_AUTO'
			) {
				auto = true;
			}
			if (
				auto &&
				node.name === 'SettingsSelect' &&
				node.attributes.some(
					(attr: any) =>
						attr.type === 'Binding' &&
						attr.expression.property?.name === 'NATIVE_AGENT_AUTO_REVIEWER'
				)
			) {
				choices.push(
					node.children
						.filter((item: any) => item.name === 'option')
						.map(
							(item: any) =>
								item.attributes.find((attr: any) => attr.name === 'value').value[0].data
						)
				);
			}
			for (const child of node.children ?? []) visit(child, auto);
		}
		visit(component.html);
		expect(choices).toEqual([['webui', 'native']]);
	});

	it('defaults to WebUI and saves the selected reviewer independently of the Auto engine', async () => {
		const form = createForm({ TOOL_PERMISSIONS_AUTO_ENGINE: 'decisions' });
		expect(form.config.NATIVE_AGENT_AUTO_REVIEWER).toBe('webui');
		form.config.NATIVE_AGENT_AUTO_REVIEWER = 'native';
		await form.save();
		const saved = form.updateChatConfig.mock.calls[0][1];
		expect(saved).toMatchObject({
			NATIVE_AGENT_AUTO_REVIEWER: 'native',
			TOOL_PERMISSIONS_AUTO_ENGINE: 'decisions'
		});
		expect(createForm(saved).config.NATIVE_AGENT_AUTO_REVIEWER).toBe('native');
	});
});
