import { render } from 'svelte/server';
import { writable } from 'svelte/store';
import { describe, expect, it, vi } from 'vitest';
import Capabilities from './Capabilities.svelte';

vi.mock('$lib/stores', async () => {
	const { writable } = await import('svelte/store');
	return {
		settings: writable({}),
		config: writable({ features: {} }),
		visibleControls: writable({ 'model_editor.tools.files': true })
	};
});

describe('Files in the model editor', () => {
	it.each([
		{ functionCalling: null, overrides: {}, visible: true },
		{ functionCalling: 'native', overrides: {}, visible: true },
		{ functionCalling: 'legacy', overrides: {}, visible: false },
		{ functionCalling: 'legacy', overrides: { file_context: false }, visible: true },
		{ functionCalling: 'native', overrides: { file_context: true }, visible: false },
		{ functionCalling: 'native', overrides: { file_upload: false }, visible: false },
		{ functionCalling: 'native', overrides: { builtin_tools: false }, visible: false }
	])(
		'uses the effective preload setting for $functionCalling with $overrides',
		({ functionCalling, overrides, visible }) => {
			const capabilities = { file_upload: true, builtin_tools: true, ...overrides };
			const html = render(Capabilities, {
				props: { capabilities, functionCalling },
				context: new Map([['i18n', writable({ t: (key: string) => key })]])
			}).body;
			// Files is the only visible tool, so the section appears exactly when Files is available.
			expect(html.includes('settings.admin.models.builtinTools.title')).toBe(visible);
			expect(capabilities).toEqual({ file_upload: true, builtin_tools: true, ...overrides });
		}
	);
});
