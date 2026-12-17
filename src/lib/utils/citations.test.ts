import { describe, expect, it } from 'vitest';
import {
	getCarriedSources,
	getCitationPreview,
	getCitations,
	getCitationSourceTitles
} from './citations';

const search = (...urls: string[]) => ({
	source: { id: 'search_web', name: 'search_web' },
	document: urls.map((url) => `Snippet for ${url}`),
	metadata: urls.map((url) => ({ source: url, name: 'Same title', url }))
});

describe('citation numbering', () => {
	it('keeps different URLs with the same title as separate numbered sources', () => {
		const sources = [search('https://example.test/one', 'https://example.test/two')];
		expect(getCitationSourceTitles(sources)).toEqual(['Same title', 'Same title']);
		expect(getCitations(sources).map((citation) => citation.source.url)).toEqual([
			'https://example.test/one',
			'https://example.test/two'
		]);
	});

	it('reuses a searched URL after fetch and keeps subsequent card indexes aligned', () => {
		const sources = [
			search('https://example.test/one', 'https://example.test/two'),
			{
				source: { id: 'https://example.test/one', name: 'https://example.test/one' },
				document: ['Fetched preview'],
				metadata: [{ source: 'https://example.test/one', name: 'https://example.test/one' }]
			},
			search('https://example.test/three')
		];
		const citations = getCitations(sources);
		expect(getCitationSourceTitles(sources)).toEqual(['Same title', 'Same title', 'Same title']);
		expect(citations.map((citation) => citation.id)).toEqual([
			'https://example.test/one',
			'https://example.test/two',
			'https://example.test/three'
		]);
		expect(citations[0].document).toEqual([
			'Snippet for https://example.test/one',
			'Fetched preview'
		]);
		expect(citations[2].source.url).toBe('https://example.test/three');
	});

	it('uses the backend identity fallback and insertion order for files mixed with web sources', () => {
		const sources = [
			{
				source: { id: 'file-1', name: 'manual.txt', type: 'file' },
				document: ['File evidence'],
				metadata: [{ source: '', name: 'manual.txt' }],
				distances: [0]
			},
			search('https://example.test/one')
		];
		expect(getCitations(sources).map((citation) => citation.id)).toEqual([
			'file-1',
			'https://example.test/one'
		]);
		expect(getCitationSourceTitles(sources)).toEqual(['manual.txt', 'Same title']);
		expect(getCitations(sources)[0].distances).toEqual([0]);
	});

	it('preserves input sources and metadata while grouping previews', () => {
		const sources = [search('https://example.test/one'), search('https://example.test/one')];
		const original = structuredClone(sources);
		expect(getCitations(sources)[0].metadata).toHaveLength(2);
		expect(sources).toEqual(original);
	});

	it('uses the source ID as the card title when no display name is provided', () => {
		const sources = [{ source: { id: 'file-1' }, document: ['Evidence'], metadata: [{}] }];
		expect(getCitations(sources)[0].source.name).toBe('file-1');
		expect(getCitationSourceTitles(sources)).toEqual(['file-1']);
	});

	it('does not provide numbered citation labels when citations are disabled', () => {
		expect(getCitationSourceTitles([search('https://example.test/one')], false)).toEqual([]);
	});

	it('accepts absent and empty sources', () => {
		expect(getCitations(null)).toEqual([]);
		expect(getCitations([{}])).toEqual([]);
		expect(getCitationSourceTitles(undefined)).toEqual([]);
	});
});

describe('external knowledge citation titles', () => {
	it('retains external titles while linking to the stable URL identity', () => {
		const sources = [
			{
				source: { id: 'knowledge', name: 'Knowledge title' },
				document: ['Evidence'],
				metadata: [{ source: 'https://example.test/knowledge', external: true }]
			}
		];
		const citation = getCitations(sources)[0];
		expect(citation.source.name).toBe('Knowledge title');
		expect(citation.source.url).toBe('https://example.test/knowledge');
		expect(getCitationSourceTitles(sources)).toEqual(['Knowledge title']);
	});
});

describe('saved branch citations', () => {
	it('carries paragraph offsets and page metadata only from the active branch', () => {
		const source = {
			source: { id: 'guide' },
			document: ['A paragraph in a PDF'],
			metadata: [{ page: 2 }],
			paragraphs: [[{ id: 4, start: 2, end: 11 }]],
			citation_ids: [8]
		};
		const messages = {
			parent: { sources: [source] },
			sibling: { sources: [{ ...source, citation_ids: [9] }] }
		};
		const original = structuredClone(messages);
		const carried = getCarriedSources(messages, {
			parentId: 'parent',
			content: 'One paragraph [8#4] and an unavailable source [9]'
		});
		expect(carried).toHaveLength(1);
		const [citation] = getCitations(carried);
		expect(citation.number).toBe(8);
		expect(getCitationPreview(citation, [4])).toMatchObject({ page: 3, passage: 'paragraph' });
		expect(messages).toEqual(original);
	});
	it('keeps legacy numbering local and does not replace a current saved source', () => {
		const current = search('https://example.test/one', 'https://example.test/two');
		expect(getCitations([current]).map((c) => c.number)).toEqual([1, 2]);
		const sources = [{ ...current, citation_ids: [7, 3] }];
		expect(getCitations(sources).map((c) => c.number)).toEqual([7, 3]);
		expect(
			getCarriedSources({ parent: { sources } }, { parentId: 'parent', content: '[7, 3]', sources })
		).toEqual([]);
	});
});
