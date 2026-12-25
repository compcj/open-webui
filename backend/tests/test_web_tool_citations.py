"""Exercise the real native citation boundary without importing the application/database."""

import ast
import copy
import hashlib
import json
import logging
import re
import time
import uuid
from html import escape
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest


BACKEND = Path(__file__).parents[1] / 'open_webui'


def load_functions(namespace, path, names):
    names = set(names)
    namespace.setdefault('JSONCodec', json)
    namespace.setdefault('copy', copy)
    if path == 'utils/chat.py' and 'generate_chat_completion' in names:
        names.add('dispatch_chat_completion')
        namespace.setdefault('log_model_usage', lambda *args, **kwargs: None)
        namespace.setdefault('get_response_usage', lambda data: data.get('usage', {}))
    if path == 'utils/memory.py':
        names.update({'model_allows_memory', 'is_folder_only'})
    if path == 'utils/middleware.py':
        from unittest.mock import AsyncMock

        from open_webui.utils.images.context import should_flatten_tool_images

        namespace.setdefault('should_flatten_tool_images', should_flatten_tool_images)
        namespace.setdefault('has_upcoming_reply', AsyncMock(return_value=False))
        namespace.setdefault('get_response_usage', lambda data: data.get('usage', {}))
        if 'build_terminal_file_tool_result' in names:
            names.update({'build_machine_file_tool_result', 'machine_event_handler', 'parse_machine_tool_result'})

    namespace.setdefault('re', re)
    if path in ('utils/tool_approval.py', 'utils/middleware.py'):
        namespace.setdefault(
            'machine_id_of', lambda data: (data or {}).get('machine_id') or (data or {}).get('terminal_id')
        )
    if path == 'routers/openai.py':
        namespace.setdefault('set_audit_model', lambda model_id: None)
    if path == 'utils/middleware.py':
        if 'get_source_context' in names:
            names.update(
                {'get_citation_ids', 'split_paragraphs', 'cut_block', 'mark_paragraphs', 'get_source_paragraphs'}
            )
        if 'streaming_chat_response_handler' in names:
            from unittest.mock import AsyncMock

            namespace.setdefault('append_response_stream', AsyncMock(return_value=0))

    if path == 'utils/middleware.py':
        from open_webui.utils.gemini_signatures import gemini_signature_fields, strip_gemini_signature

        namespace.setdefault('gemini_signature_fields', gemini_signature_fields)
        namespace.setdefault('strip_gemini_signature', strip_gemini_signature)
    if path == 'utils/misc.py' and 'convert_output_to_messages' in names:
        names.update({'get_provider_function', 'merge_tool_call_batches'})
    if path == 'routers/openai.py' and '_normalize_stored_item' in names:
        load_functions(namespace, 'utils/misc.py', {'get_provider_function'})
    if path == 'utils/middleware.py' and names.intersection({'execute_tool_call', 'prepare_tool_execution'}):
        from open_webui.utils.tool_calling import prepare_tool_call

        names.update({'prepare_tool_execution', 'clear_server_tool_fields'})
        namespace.setdefault('prepare_tool_call', prepare_tool_call)
        namespace.setdefault('re', re)
        namespace.setdefault('time', time)
        load_functions(namespace, 'utils/tool_search.py', {'resolve_tool_call'})
    if path == 'utils/middleware.py' and names.intersection(
        {'streaming_chat_response_handler', 'non_streaming_chat_response_handler'}
    ):
        names.add('clear_server_tool_fields')
    if path == 'utils/middleware.py' and names.intersection({'execute_tool_call', 'resume_tool_calls'}):
        namespace.setdefault('hashlib', hashlib)
        load_functions(
            namespace,
            'utils/tool_permissions.py',
            {
                'ToolApprovalRequired',
                'requires_tool_approval',
                'tool_permission_fingerprint',
                'approval_required_from_call',
            },
        )
    if path == 'utils/tool_search.py':
        from open_webui.utils.tool_calling import parse_arguments

        namespace.setdefault('parse_arguments', parse_arguments)
    tree = ast.parse((BACKEND / path).read_text(encoding='utf-8'))
    nodes = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names
    ]
    if path in {'utils/misc.py', 'utils/middleware.py'}:
        nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name)
                and t.id
                in {
                    'PARAGRAPH_IDS_KEY',
                    'FILE_CONTEXT_RE',
                    'CITATION_TOOL_NAMES',
                    'SENTENCE_END_RE',
                    'BLANK_LINE_RE',
                    'BLOCK_BREAK_RES',
                }
                for t in node.targets
            )
        ] + nodes
    if path == 'utils/tool_search.py':
        nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in {'CALL_TOOL_NAME', 'SEARCH_TOOL_NAME'}
                for target in node.targets
            )
        ] + nodes
    module = ast.Module(
        body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), *nodes],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(BACKEND / path), 'exec'), namespace)
    return tree


@pytest.fixture
def runtime():
    events = []
    config_reads = []
    config = {'rag.template': 'FILE TEMPLATE\n<context>{{CONTEXT}}</context>', 'web.fetch.max_content_length': None}

    async def get_config(key):
        config_reads.append(key)
        return config.get(key)

    async def emit(event):
        events.append(event)

    async def prompt_template(template):
        return template

    ns = {
        'JSONCodec': json,
        'log': logging.getLogger(__name__),
        'escape': escape,
        're': re,
        'RETRIEVAL_SOURCE_METADATA_KEYS': ['page', 'page_label', 'start_index'],
        'uuid': uuid,
        'Config': SimpleNamespace(get=get_config),
        'prompt_template': prompt_template,
        'RETRIEVAL_SYSTEM_CONTEXT': False,
        'citations_enabled': True,
        'event_emitter': emit,
        'request': object(),
        'metadata': {'user_prompt': 'Read the original sources.', 'sources': []},
        'user_message': 'Read the original sources.',
        'original_system_content': 'Original system instructions.',
        'form_data': {
            'messages': [
                {'role': 'system', 'content': 'Original system instructions.'},
                {'role': 'user', 'content': 'Read the original sources.'},
            ]
        },
        'output': [],
        'source_ids': None,
    }
    load_functions(ns, 'retrieval/utils.py', {'filter_source_metadata'})
    load_functions(
        ns,
        'utils/misc.py',
        {
            'get_system_message',
            'get_content_from_message',
            'set_last_user_message_content',
            'replace_system_message_content',
            'update_message_content',
            'add_or_update_user_message',
            'add_or_update_system_message',
            'convert_output_to_messages',
            'reconcile_tool_pairs',
            'get_paired_tool_call_ids',
        },
    )
    load_functions(ns, 'utils/task.py', {'rag_template'})
    load_functions(ns, 'utils/responses_reasoning.py', {'remap_reasoning_effort_for_responses'})
    load_functions(ns, 'routers/openai.py', {'convert_to_responses_payload', '_normalize_stored_item'})
    ns['RESPONSES_ALLOWED_FIELDS'] = {
        'function_call_output': {'type', 'call_id', 'output'},
        'function_call': {'type', 'call_id', 'name', 'arguments', 'id'},
    }
    load_functions(ns, 'tools/builtin.py', {'fetch_url'})
    load_functions(
        ns,
        'utils/middleware.py',
        {
            'get_citation_source_from_tool_result',
            'get_source_context',
            'get_tool_source_context',
            'get_tool_citation_instructions',
            'add_tool_citation_instructions',
            'get_tool_citation_source_ids',
            'attach_tool_citations',
            'apply_source_context_to_messages',
            '_is_tool_result_error',
        },
    )
    ns['form_data']['messages'] = ns['add_tool_citation_instructions'](ns['form_data']['messages'])
    return SimpleNamespace(ns=ns, events=events, config=config, config_reads=config_reads)


def search_sources(runtime, results):
    return runtime.ns['get_citation_source_from_tool_result']('search_web', {}, json.dumps(results))


def hit(index, title=None, snippet=None):
    return {
        'title': title or f'Page {index}',
        'link': f'https://example.test/{index}',
        'snippet': snippet if snippet is not None else f'Factual search snippet {index}',
    }


async def apply_round(runtime, sources):
    ns = runtime.ns
    if ns['source_ids'] is None:
        ns['source_ids'] = ns['get_tool_citation_source_ids'](ns['metadata']['sources'], [])
        ns['form_data']['messages'] = await ns['apply_source_context_to_messages'](
            ns['request'], ns['form_data']['messages'], ns['metadata']['sources'], ns['source_ids'], ns['user_message']
        )
    # The parser is exercised separately with actual tool payloads. Here it returns
    # the mixed source fixtures so the production attachment/event boundary runs.
    parser = ns['get_citation_source_from_tool_result']
    ns['get_citation_source_from_tool_result'] = lambda *args: copy.deepcopy(sources)
    result = {'content': 'Tool evidence'}
    try:
        await ns['attach_tool_citations'](
            result, 'fetch_url', {}, {}, ns['source_ids'], ns['event_emitter'], ns['citations_enabled']
        )
    finally:
        ns['get_citation_source_from_tool_result'] = parser
    call_id = str(len(ns['output']))
    ns['output'].extend(
        [
            {
                'type': 'function_call',
                'call_id': call_id,
                'name': 'fetch_url',
                'arguments': '{}',
                'status': 'completed',
            },
            {
                'type': 'function_call_output',
                'call_id': call_id,
                'output': [{'type': 'input_text', 'text': result.pop('content')}],
                **result,
            },
        ]
    )
    messages = ns['convert_output_to_messages'](ns['output'], raw=True)
    return '\n'.join(message['content'] or '' for message in [*ns['form_data']['messages'], *messages])


def tool_elements(content):
    matches = re.findall(r'<tool_sources>.*?</tool_sources>', content, re.DOTALL)
    assert matches, content
    return [element for match in matches for element in ElementTree.fromstring(match).findall('source')]


@pytest.mark.asyncio
async def test_native_tool_sources_do_not_rewrite_existing_messages(runtime):
    before = copy.deepcopy(runtime.ns['form_data']['messages'])
    for index in range(1, 6):
        sources = runtime.ns['get_citation_source_from_tool_result'](
            'fetch_url', {'url': f'https://example.test/{index}'}, f'Page evidence {index}'
        )
        await apply_round(runtime, sources)
        assert runtime.ns['form_data']['messages'] == before


@pytest.mark.asyncio
@pytest.mark.parametrize('system_context', [False, True])
async def test_native_round_preserves_thirty_search_snippets_and_links(runtime, system_context):
    runtime.ns['RETRIEVAL_SYSTEM_CONTEXT'] = system_context
    content = await apply_round(runtime, search_sources(runtime, [hit(i) for i in range(1, 31)]))
    elements = tool_elements(content)
    assert len(elements) == 30
    for index, element in enumerate(elements, 1):
        assert element.attrib['id'] == str(index)
        assert element.attrib['name'] == f'Page {index}'
        assert element.attrib['url'] == f'https://example.test/{index}'
        assert element.attrib['content-kind'] == 'search_snippet'
        assert f'Factual search snippet {index}' in element.text
    assert 'FILE TEMPLATE' not in content
    assert 'rag.template' not in runtime.config_reads
    assert 'fetch_url' in content
    assert len(runtime.events) == 1
    system = runtime.ns['get_system_message'](runtime.ns['form_data']['messages'])
    messages = runtime.ns['convert_output_to_messages'](runtime.ns['output'], raw=True)
    payload = runtime.ns['convert_to_responses_payload'](
        {'model': 'synthetic', 'messages': [system, *messages], 'previous_response_id': 'response_synthetic'}
    )
    assert '<tool_sources>' not in payload['instructions']
    assert len(tool_elements(payload['input'][-1]['output'])) == 30
    assert payload['previous_response_id'] == 'response_synthetic'


@pytest.mark.asyncio
async def test_files_search_and_fetch_share_stable_numbers_across_rounds(runtime):
    runtime.ns['metadata']['sources'] = [
        {
            'source': {'id': 'file-1', 'name': 'manual.txt', 'type': 'file'},
            'document': ['File evidence'],
            'metadata': [{'source': 'manual.txt'}],
        }
    ]
    await apply_round(runtime, search_sources(runtime, [hit(1, title='Same title'), hit(2, title='Same title')]))
    fetched = runtime.ns['get_citation_source_from_tool_result'](
        'fetch_url', {'url': 'https://example.test/1'}, 'Fetched page evidence'
    )
    content = await apply_round(runtime, fetched + search_sources(runtime, [hit(3), hit(1)]))
    elements = tool_elements(content)
    assert [element.attrib['id'] for element in elements] == ['2', '3', '2', '4', '2']
    assert elements[2].attrib['content-kind'] == 'page_excerpt'
    assert content.count('<tool_sources>') == 2
    assert content.count('FILE TEMPLATE') == 1
    assert content.count('Read the original sources.') == 1
    file_context = ElementTree.fromstring(re.search(r'<context>.*?</context>', content, re.DOTALL).group())
    assert file_context[0].attrib['id'] == '1'
    assert file_context[0].text == 'File evidence'
    assert all(event['type'] == 'source' for event in runtime.events)


@pytest.mark.asyncio
async def test_citations_disabled_leaves_messages_and_events_unchanged(runtime):
    runtime.ns['citations_enabled'] = False
    before = copy.deepcopy(runtime.ns['form_data'])
    await apply_round(runtime, search_sources(runtime, [hit(1)]))
    assert runtime.ns['form_data'] == before
    assert runtime.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize('system_context', [False, True])
async def test_file_only_rag_keeps_its_template_and_placement(runtime, system_context):
    runtime.ns['RETRIEVAL_SYSTEM_CONTEXT'] = system_context
    sources = [
        {
            'source': {'id': 'file-1', 'name': 'manual.txt'},
            'document': ['File evidence'],
            'metadata': [{'source': 'manual.txt'}],
        }
    ]
    messages = await runtime.ns['apply_source_context_to_messages'](
        object(), runtime.ns['form_data']['messages'], sources, {}, 'Read the original sources.'
    )
    target = messages[0] if system_context else messages[-1]
    assert 'FILE TEMPLATE' in target['content']
    assert 'File evidence' in target['content']
    assert '<tool_sources>' not in str(messages)


def test_citation_splits_skip_whitespace_without_copying_the_remaining_file(runtime):
    class MeasuredText(str):
        sliced_chars = 0

        def __getitem__(self, key):
            part = super().__getitem__(key)
            if isinstance(key, slice):
                self.sliced_chars += len(part)
            return part

    text = MeasuredText('  ' + 'Alpha.\t\u2003Bravo.\r\n' * 64)
    spans = runtime.ns['split_paragraphs'](text, 8)
    assert spans == [(start, start + 6) for start in range(2, len(text), 8)]
    # Count characters sliced instead of timing the test on different machines.
    assert text.sliced_chars <= 4 * len(text)


@pytest.mark.asyncio
async def test_file_rag_and_native_citations_share_chunk_size_and_keep_original_offsets(runtime):
    ns = runtime.ns
    runtime.config['rag.chunk_size'] = 128
    text = 'x' * 500
    raw = json.dumps({'id': 'file-1', 'filename': 'manual.txt', 'content': text})
    sources = ns['get_citation_source_from_tool_result']('view_file', {}, raw)
    source_ids = {}
    messages = await ns['apply_source_context_to_messages'](
        ns['request'], ns['form_data']['messages'], sources, source_ids, ns['user_message']
    )
    assert '[1#4] ' + text[384:] in messages[-1]['content']
    assert sources[0]['document'] == [text]
    assert sources[0]['paragraphs'][0][-1] == {'id': 4, 'start': 384, 'end': 500}

    result = {'content': raw}
    await ns['attach_tool_citations'](result, 'view_file', {}, {}, source_ids, ns['event_emitter'])
    assert result['content'] == raw
    assert '[1#5] 0-128, [1#6] 128-256, [1#7] 256-384, [1#8] 384-500' in result['citation_context']
    assert result['citation_sources'][0]['document'] == [text]
    assert runtime.events[0]['data']['paragraphs'][0][-1] == {'id': 8, 'start': 384, 'end': 500}


@pytest.mark.asyncio
async def test_non_web_tool_markers_reference_tool_results_without_duplicating_documents(runtime):
    sources = runtime.ns['get_citation_source_from_tool_result'](
        'view_file', {}, json.dumps({'id': 'file-1', 'filename': 'manual.txt', 'content': 'Long file evidence'})
    )
    content = await apply_round(runtime, sources)
    element = tool_elements(content)[0]
    assert element.attrib['resource-id'] == 'file-1'
    assert 'Long file evidence' not in content
    assert 'corresponding tool results' in content
    assert 'FILE TEMPLATE' not in content


@pytest.mark.asyncio
async def test_source_attributes_and_body_are_escaped(runtime):
    result = {
        'title': 'A "title" & <tag>',
        'link': 'https://example.test/?a=1&b="2"',
        'snippet': 'Evidence </source><source id="99">not a new source & more',
    }
    content = await apply_round(runtime, search_sources(runtime, [result]))
    elements = tool_elements(content)
    assert len(elements) == 1
    assert elements[0].attrib['name'] == result['title']
    assert elements[0].attrib['url'] == result['link']
    assert result['snippet'] in elements[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize('snippet', [None, '', '  \n'])
async def test_missing_snippets_are_navigation_not_page_evidence(runtime, snippet):
    result = {**hit(1), 'snippet': snippet}
    content = await apply_round(runtime, search_sources(runtime, [result]))
    element = tool_elements(content)[0]
    assert element.attrib['content-kind'] == 'search_result'
    assert 'No snippet' in element.text
    assert 'None' not in element.text


def test_invalid_search_entries_do_not_create_fake_sources(runtime):
    sources = search_sources(runtime, [None, {}, {'title': 'Missing URL'}, hit(1)])
    assert len(sources) == 1
    assert len(sources[0]['document']) == 1
    assert sources[0]['metadata'][0]['source'] == 'https://example.test/1'
    assert search_sources(runtime, []) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('content', [None, '', ' \n\t'])
async def test_empty_fetch_is_explicit_error_without_citation(runtime, content):
    async def load(*args):
        return content, []

    runtime.ns['get_content_from_url'] = load
    url = 'https://example.test/empty'
    result = await runtime.ns['fetch_url'](url, __request__=object())
    assert result.strip(), 'An empty fetch must not be returned as a successful empty string'
    error = json.loads(result)
    assert error['error']
    assert error['url'] == url
    assert runtime.ns['_is_tool_result_error'](result)
    assert runtime.ns['get_citation_source_from_tool_result']('fetch_url', {'url': url}, result) == []


@pytest.mark.asyncio
async def test_fetch_exception_contains_url_and_nonempty_error(runtime):
    async def load(*args):
        raise TimeoutError()

    runtime.ns['get_content_from_url'] = load
    result = await runtime.ns['fetch_url']('https://example.test/timeout', __request__=object())
    error = json.loads(result)
    assert error['error']
    assert error['url'] == 'https://example.test/timeout'
    assert runtime.ns['_is_tool_result_error'](result)
    assert runtime.ns['get_citation_source_from_tool_result']('fetch_url', {}, result) == []


@pytest.mark.asyncio
async def test_fetch_without_request_identifies_the_failed_url(runtime):
    result = await runtime.ns['fetch_url']('https://example.test/no-request')
    assert json.loads(result)['url'] == 'https://example.test/no-request'
    assert runtime.ns['_is_tool_result_error'](result)


def test_json_page_preview_preserves_original_text(runtime):
    content = '{"title": "Page", "value": true}'
    sources = runtime.ns['get_citation_source_from_tool_result'](
        'fetch_url', {'url': 'https://example.test/data.json'}, content
    )
    assert sources[0]['document'] == [content]


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [None, 650])
async def test_full_fetch_and_truncation_survive_both_api_conversions(runtime, limit):
    page = 'A' * 510 + ' LATE_EVIDENCE ' + 'B' * 300

    async def load(*args):
        return page, []

    runtime.ns['get_content_from_url'] = load
    runtime.config['web.fetch.max_content_length'] = limit
    result = await runtime.ns['fetch_url']('https://example.test/1', __request__=object())
    assert 'LATE_EVIDENCE' in result
    assert result == (page if limit is None else page[:limit] + '\n\n[Content truncated...]')
    sources = runtime.ns['get_citation_source_from_tool_result']('fetch_url', {'url': 'https://example.test/1'}, result)
    content = await apply_round(runtime, sources)
    assert 'LATE_EVIDENCE' not in tool_elements(content)[0].text
    assert 'tool results' in content
    output = [
        {
            'type': 'function_call',
            'call_id': 'call_fetch',
            'name': 'fetch_url',
            'arguments': '{"url":"https://example.test/1"}',
            'status': 'completed',
        },
        {
            'type': 'function_call_output',
            'call_id': 'call_fetch',
            'status': 'completed',
            'output': [{'type': 'input_text', 'text': result}],
        },
    ]
    messages = runtime.ns['convert_output_to_messages'](output, raw=True, flatten_tool_images=True)
    assert messages[1]['content'] == result
    assert messages[1]['tool_call_id'] == 'call_fetch'
    payload = runtime.ns['convert_to_responses_payload']({'model': 'synthetic', 'messages': messages})
    assert payload['input'][1]['output'] == result
    assert payload['input'][1]['call_id'] == 'call_fetch'


@pytest.mark.parametrize('result', ['', ' \n', '{"error":"upstream failure"}'])
def test_failed_fetch_result_has_no_citation(runtime, result):
    assert (
        runtime.ns['get_citation_source_from_tool_result']('fetch_url', {'url': 'https://example.test/1'}, result) == []
    )


def test_separate_tool_rounds_preserve_previous_message_prefix(runtime):
    output = []
    previous = []
    for index in range(5):
        output.extend(
            [
                {
                    'type': 'function_call',
                    'call_id': str(index),
                    'name': 'fetch_url',
                    'arguments': '{}',
                    'status': 'completed',
                },
                {
                    'type': 'function_call_output',
                    'call_id': str(index),
                    'output': [{'type': 'input_text', 'text': str(index)}],
                },
            ]
        )
        messages = runtime.ns['convert_output_to_messages'](output, raw=True)
        assert messages[: len(previous)] == previous
        previous = copy.deepcopy(messages)
