import { readFileSync } from 'node:fs';
import { parse } from 'svelte/compiler';
import { render } from 'svelte/server';
import { writable } from 'svelte/store';
import { ScriptTarget, transpileModule } from 'typescript';
import { describe, expect, it, vi } from 'vitest';
import AddConnectionModal from './AddConnectionModal.svelte';
import AddToolServerModal from './AddToolServerModal.svelte';

vi.mock('$lib/components/common/ConfirmDialog.svelte', () => ({ default: () => {} }));
vi.mock('$lib/components/common/Switch.svelte', () => ({ default: () => {} }));
vi.mock('$lib/components/common/Modal.svelte', () => ({
	default: (renderer: unknown, props: any) => props.children?.(renderer)
}));
vi.mock('$lib/components/workspace/common/AccessControlModal.svelte', () => ({
	default: () => {}
}));
vi.mock('$lib/stores', async () => ({
	settings: (await import('svelte/store')).writable({})
}));
vi.mock('$lib/apis', () => ({}));
vi.mock('$lib/apis/configs', () => ({}));
vi.mock('$lib/apis/files', () => ({}));
vi.mock('$lib/apis/openai', () => ({}));
vi.mock('$lib/apis/ollama', () => ({}));
vi.mock('$lib/utils', () => ({}));

const context = new Map([['i18n', writable({ t: (key: string) => key })]]);
const toolModal = (props = {}) =>
	render(AddToolServerModal, { props: { show: true, ...props }, context }).body;

describe('connection controls', () => {
	it.each([true, false])(
		'offers one filter and access button for admin servers (OpenAPI %s)',
		(openapi) => {
			const html = toolModal({ openapi });
			expect(html.match(/id="function-name-filter-list"/g)).toHaveLength(1);
			expect(html.match(/>Access( Control)?</g)).toHaveLength(1);
			expect(html.includes('value="oauth_2.1_cimd"')).toBe(!openapi);
		}
	);

	it('keeps server controls out of personal tool connections', () => {
		const html = toolModal({ direct: true });
		expect(html).not.toContain('id="function-name-filter-list"');
		expect(html).not.toContain('Access Control');
		expect(html).not.toContain('>Access<');
		expect(html).not.toContain('value="oauth_2.1_cimd"');
	});

	it('shows the saved OAuth registration and discovery action on first render', () => {
		const html = toolModal({
			edit: true,
			connection: {
				type: 'mcp',
				url: 'https://example.test',
				auth_type: 'oauth_2.1_cimd',
				info: { id: 'existing', oauth_client_info: 'saved-registration' }
			}
		});
		expect(html).toContain('Authorize OAuth');
		expect(html).not.toContain('Not Registered');
		expect(html).toContain('aria-label="Check OAuth Discovery"');
	});

	it('labels local verification on first render of a saved JSON specification', () => {
		const html = toolModal({
			direct: true,
			edit: true,
			connection: { type: 'openapi', spec_type: 'json', spec: '{"paths":{}}' }
		});
		expect(html).toContain('aria-label="Verify"');
	});

	it('prompts for a supported personal method instead of showing registration controls', () => {
		const html = toolModal({
			direct: true,
			connection: { type: 'mcp', auth_type: 'oauth_2.1_cimd' }
		});
		expect(html).toContain('Select an auth method');
		expect(html).not.toContain('Register Client');
	});

	it.each([
		[false, false, true],
		[true, false, false],
		[false, true, false]
	])('limits AWS authentication for direct=%s and Ollama=%s', (direct, ollama, visible) => {
		const html = render(AddConnectionModal, {
			props: { show: true, direct, ollama },
			context
		}).body;
		expect(html.includes('value="aws_sigv4"')).toBe(visible);
	});
});

// Exercise the form handlers with synthetic inputs and no network requests.
const source = readFileSync(new URL('./AddToolServerModal.svelte', import.meta.url), 'utf8');
const declarations = parse(source)
	.instance!.content.body.flatMap((node: any) => {
		const declaration = node.type === 'ExportNamedDeclaration' ? node.declaration : node;
		return declaration?.type === 'VariableDeclaration'
			? [source.slice(declaration.start, declaration.end)]
			: [];
	})
	.join('\n');
const createModal = new Function(
	'personal',
	'saved',
	'deps',
	transpileModule(
		`
		const getContext = () => ({}), fileSaver = {}, tick = async () => {};
		const slugify = name => name;
		const { getToolServerData, registerOAuthClient, initiateOAuthRedirect, toast } = deps;
		const localStorage = {}, $i18n = {t: key => key};
		const FileReader = class {
			readAsText(data) { this.onload({target: {result: JSON.stringify(data)}}); }
		};
		${declarations}
		return (async () => {
			direct = personal;
			connection = saved;
			edit = Boolean(saved);
			await init();
			name = 'Sample';
			if (!saved) url = 'https://example.test/';
			return {
				save: async () => {
					let submitted;
					onSubmit = async value => { submitted = value; };
					await submitHandler();
					return submitted;
				},
				importServer: data => importHandler({target: {files:[data]}}),
				chooseAuth: changeAuthType,
				chooseType: changeServerType,
				setId: value => { id = value; },
				setUrl: value => { url = value; },
				rename: value => { name = value; updateGeneratedId(); },
				authorize: authorizeOAuthHandler,
				register: registerOAuthClientHandler,
				verify: verifyHandler,
				...deps
			};
		})();
		`,
		{ compilerOptions: { target: ScriptTarget.ES2022 } }
	).outputText
);

const form = (personal: boolean, saved?: object) =>
	createModal(personal, saved && { url: 'https://example.test/', ...saved }, {
		getToolServerData: vi.fn(async () => ({})),
		registerOAuthClient: vi.fn(async () => ({ oauth_client_info: 'new-registration' })),
		initiateOAuthRedirect: vi.fn(),
		toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() }
	});
const submit = async (personal: boolean, saved?: object) => (await form(personal, saved)).save();

describe('tool server save', () => {
	it('creates personal OpenAPI and admin MCP servers independently', async () => {
		expect(await submit(true)).toMatchObject({
			type: 'openapi',
			path: 'openapi.json',
			url: 'https://example.test'
		});
		expect(await submit(false)).toMatchObject({ type: 'mcp', url: 'https://example.test/' });
	});
	it('repairs personal servers saved as MCP without losing their spec path', async () => {
		expect(await submit(true, { type: 'mcp', path: '/custom.json' })).toMatchObject({
			type: 'openapi',
			path: '/custom.json'
		});
	});
	it('preserves registered MCP client details on edit', async () => {
		const saved = {
			type: 'mcp',
			auth_type: 'oauth_2.1_cimd',
			info: { id: 'example', oauth_client_info: { client_id: 'https://example.test/client.json' } }
		};
		expect(await submit(false, saved)).toMatchObject(saved);
	});
});

describe('personal OpenAPI verification and import', () => {
	it('rejects unsupported imported auth before applying any edits', async () => {
		const modal = await form(true, { auth_type: 'none', path: '/old.json' });
		await modal.importServer({
			type: 'mcp',
			auth_type: 'oauth_2.1_cimd',
			url: 'https://other.test',
			path: '/new.json'
		});
		expect(modal.toast.error).toHaveBeenCalled();
		expect(await modal.save()).toMatchObject({
			auth_type: 'none',
			url: 'https://example.test',
			path: '/old.json'
		});
	});

	it('requires a supported choice for existing incompatible auth', async () => {
		const modal = await form(true, {
			type: 'mcp',
			auth_type: 'oauth_2.1',
			info: { oauth_client_info: 'old-registration' }
		});
		await modal.verify();
		expect(modal.getToolServerData).not.toHaveBeenCalled();
		expect(await modal.save()).toBeUndefined();
		modal.chooseAuth('none');
		const server = await modal.save();
		expect(server).toMatchObject({ type: 'openapi', auth_type: 'none' });
		expect(server.info).not.toHaveProperty('oauth_client_info');
	});

	it('fetches the imported URL only for a URL spec', async () => {
		const modal = await form(true);
		await modal.importServer({ type: 'mcp', auth_type: 'none', path: '/new.json' });
		await modal.verify();
		expect(modal.getToolServerData).toHaveBeenCalledOnce();
		expect(modal.getToolServerData).toHaveBeenCalledWith(null, 'https://example.test/new.json');
		expect(await modal.save()).toMatchObject({
			type: 'openapi',
			auth_type: 'none',
			path: '/new.json'
		});
	});

	it('checks pasted OpenAPI locally and persists it', async () => {
		const spec = { openapi: '3.1.0', paths: {} };
		const modal = await form(true, { spec_type: 'json', spec: JSON.stringify(spec) });
		await modal.verify();
		expect(modal.getToolServerData).not.toHaveBeenCalled();
		expect(modal.toast.success).toHaveBeenCalledOnce();
		expect(JSON.parse((await modal.save()).spec)).toEqual(spec);
	});

	it.each(['{', 'null', '{}', '{"paths":[]}'])(
		'rejects an invalid pasted spec %s locally',
		async (spec) => {
			const modal = await form(true, { spec_type: 'json', spec });
			await modal.verify();
			expect(modal.getToolServerData).not.toHaveBeenCalled();
			expect(modal.toast.error).toHaveBeenCalledOnce();
			expect(await modal.save()).toBeUndefined();
		}
	);
});

describe('MCP registration', () => {
	const saved = {
		type: 'mcp',
		url: 'https://example.test/mcp',
		auth_type: 'oauth_2.1',
		info: { id: 'example', oauth_client_info: 'old-registration' }
	};
	const cimd = { ...saved, auth_type: 'oauth_2.1_cimd' };

	it.each(['URL', 'ID'])('binds completed registration to the server %s', async (field) => {
		const modal = await form(false, cimd);
		modal.authorize();
		expect(modal.initiateOAuthRedirect).toHaveBeenCalledOnce();
		await modal.register();
		if (field === 'URL') modal.setUrl('https://new.test/mcp');
		else modal.setId('new');
		modal.authorize();
		expect(modal.initiateOAuthRedirect).toHaveBeenCalledOnce();
		expect(await modal.save()).toBeUndefined();
		await modal.register();
		modal.authorize();
		expect(modal.initiateOAuthRedirect).toHaveBeenCalledOnce();
		expect(await modal.save()).toMatchObject({
			url: field === 'URL' ? 'https://new.test/mcp' : saved.url,
			info: { id: field === 'ID' ? 'new' : saved.info.id, oauth_client_info: 'new-registration' }
		});
	});

	it.each(['URL', 'ID'])('ignores pending registration after a change to the %s', async (field) => {
		const modal = await form(false, cimd);
		const pending = modal.register();
		if (field === 'URL') modal.setUrl('https://new.test/mcp');
		else modal.setId('new');
		await pending;
		expect(modal.toast.success).not.toHaveBeenCalled();
		expect(await modal.save()).toBeUndefined();
	});

	it('does not apply stored registration to an imported URL with the same method', async () => {
		const modal = await form(false, cimd);
		await modal.importServer({ auth_type: cimd.auth_type, url: 'https://new.test/mcp' });
		expect(await modal.save()).toBeUndefined();
		modal.setUrl(cimd.url);
		expect(await modal.save()).toMatchObject(cimd);
	});

	it('keeps a manually entered ID when changing registration method and name', async () => {
		const modal = await form(false);
		modal.rename('Generated');
		modal.setId('manual-id');
		modal.chooseAuth('oauth_2.1');
		await modal.register();
		modal.chooseAuth('oauth_2.1_cimd');
		modal.rename('Updated');
		await modal.register();
		expect((await modal.save()).info.id).toBe('manual-id');
	});

	it('requires fresh registration when switching to CIMD', async () => {
		const modal = await form(false, saved);
		modal.chooseAuth('oauth_2.1_cimd');
		expect(await modal.save()).toBeUndefined();
		await modal.register();
		expect(await modal.save()).toMatchObject({
			auth_type: 'oauth_2.1_cimd',
			info: { oauth_client_info: 'new-registration' }
		});
	});
	it('ignores a registration response for the previous method', async () => {
		const modal = await form(false, saved);
		const pending = modal.register();
		modal.chooseAuth('oauth_2.1_cimd');
		modal.chooseAuth('oauth_2.1');
		await pending;
		expect(await modal.save()).toBeUndefined();
	});
	it('discards registration when importing a different method', async () => {
		const modal = await form(false, saved);
		await modal.importServer({ type: 'mcp', auth_type: 'bearer' });
		const server = await modal.save();
		expect(server.auth_type).toBe('bearer');
		expect(server.info).not.toHaveProperty('oauth_client_info');
	});
	it('requires a supported method when switching an OAuth MCP server to OpenAPI', async () => {
		const modal = await form(false, { ...saved, auth_type: 'oauth_2.1_cimd' });
		modal.chooseType('openapi');
		expect(await modal.save()).toBeUndefined();
		modal.chooseAuth('system_oauth');
		const server = await modal.save();
		expect(server).toMatchObject({ type: 'openapi', auth_type: 'system_oauth' });
		expect(server.info).not.toHaveProperty('oauth_client_info');
	});
	it('does not carry a dynamic registration into the static fallback', async () => {
		const modal = await form(false, saved);
		modal.registerOAuthClient.mockRejectedValueOnce(new Error('Unsupported'));
		await modal.register();
		expect(await modal.save()).toBeUndefined();
		expect(modal.toast.error).toHaveBeenLastCalledWith('Please register the OAuth client');
	});
});
