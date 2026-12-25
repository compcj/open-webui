import { afterEach, describe, expect, it, vi } from 'vitest';
import { verifyOpenAIConnection } from './index';

afterEach(() => {
	vi.unstubAllGlobals();
});

describe('server connection verification errors', () => {
	const url = 'https://gateway.example.test/v1';

	it.each(['anthropic', 'gemini'])('shows the %s discovery error', async (api_type) => {
		const connection = { url, key: 'synthetic', config: { api_type } };
		const fetcher = vi
			.fn()
			.mockResolvedValueOnce(
				Response.json({ detail: { error: { message: 'Rate limited' } } }, { status: 429 })
			)
			.mockResolvedValueOnce(
				Response.json({ detail: 'Invalid pagination cursor' }, { status: 502 })
			);
		vi.stubGlobal('fetch', fetcher);
		await expect(verifyOpenAIConnection('synthetic', connection)).rejects.toBe('Rate limited');
		await expect(verifyOpenAIConnection('synthetic', connection)).rejects.toBe(
			'Invalid pagination cursor'
		);
		expect(fetcher).toHaveBeenCalledWith(
			expect.stringMatching(/\/verify$/),
			expect.objectContaining({ method: 'POST', body: JSON.stringify(connection) })
		);
	});

	it.each([true, false])('retains OpenAI errors with direct set to %s', async (direct) => {
		vi.stubGlobal('fetch', async () =>
			Response.json({ error: { message: 'Unauthorized' } }, { status: 401 })
		);
		await expect(verifyOpenAIConnection('synthetic', { url }, direct)).rejects.toBe(
			'OpenAI: Unauthorized'
		);
	});
});
