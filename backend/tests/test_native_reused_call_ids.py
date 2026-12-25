"""Reused native provider IDs stay distinct during execution and round-trip on the wire."""

import copy
import json
from unittest.mock import AsyncMock

import pytest

from open_webui.utils.native_providers import build_request, make_binding, stream_response
from test_streaming_error_recovery import chat_chunk, runtime
from test_web_tool_citations import load_functions

BASE = 'https://gateway.example.test/v1'
MODEL = 'synthetic-provider'


def test_native_call_ids_come_only_from_the_current_round_and_follow_projection_order():
    ns = {'copy': copy, 'output_id': lambda prefix: 'reasoning'}
    load_functions(ns, 'utils/middleware.py', {'append_native_streamed_reasoning'})
    details = [
        {
            'type': 'reasoning.native',
            'format': 'open-webui-native-v1',
            'data': {
                'projection': {'tool_calls': [{'id': 'a'}, {'id': 'b'}]},
                'execution_call_ids': ['untrusted'],
            },
        }
    ]
    original = copy.deepcopy(details)
    for mapping in (None, {'a': 'local'}, {'a': 'a', 'b': 'b'}, {'a': 'local', 'different': 'b'}):
        item = ns['append_native_streamed_reasoning']([], details, mapping)
        assert 'execution_call_ids' not in item['reasoning_details'][0]['data']
    item = ns['append_native_streamed_reasoning']([], details, {'b': 'local', 'a': 'a'})
    assert item['reasoning_details'][0]['data']['execution_call_ids'] == ['a', 'local']
    assert details == original


async def native_round(kind, binding, provider_id, signature):
    if kind == 'gemini':
        call = {'name': 'test_tool', 'args': {}}
        if provider_id:
            call['id'] = provider_id
        parts = [{'functionCall': call, 'thoughtSignature': signature}]
        events = [{'candidates': [{'content': {'parts': parts}, 'finishReason': 'STOP'}]}]
    else:
        events = [
            {'type': 'message_start', 'message': {'id': signature}},
            {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}},
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': signature}},
            {'type': 'content_block_stop', 'index': 0},
            {
                'type': 'content_block_start',
                'index': 1,
                'content_block': {'type': 'tool_use', 'name': 'test_tool', 'id': provider_id, 'input': {}},
            },
            {'type': 'content_block_stop', 'index': 1},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}},
            {'type': 'message_stop'},
        ]

    async def chunks():
        for event in events:
            yield f'data: {json.dumps(event)}\n\n'.encode()

    return [part.decode() async for part in stream_response(kind, chunks(), MODEL, binding)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'kind,provider_id', [('anthropic', 'shared'), ('gemini', 'call_gemini_shared'), ('gemini', None)]
)
async def test_signed_native_reused_call_ids_survive_continuation_and_reload(runtime, kind, provider_id):
    binding = make_binding(kind, BASE, MODEL)
    first = await native_round(kind, binding, provider_id, 'first')
    second = await native_round(kind, binding, provider_id, 'second')

    def setup(ctx, ns, response_for):
        load_functions(ns, 'utils/middleware.py', {'append_native_streamed_reasoning'})
        ns['CHAT_RESPONSE_MAX_TOOL_CALL_ITERATIONS'] = 3
        ns['generate_chat_completion'] = AsyncMock(
            side_effect=[response_for(second), response_for([chat_chunk('Done', 'stop')])]
        )

    await runtime.run(first, setup=setup)
    assert runtime.saved.get('error') is None
    ns = runtime.ns
    ids = [invocation.args[-1]['id'] for invocation in ns['execute_tool_call'].await_args_list]
    assert len(set(ids)) == len(ids) == 2
    live = ns['generate_chat_completion'].await_args.args[1]['messages']
    saved = json.loads(json.dumps(runtime.saved['output'], sort_keys=True))
    reloaded = ns['convert_output_to_messages'](saved, raw=True)
    for messages in (live, reloaded):
        assert [call['id'] for msg in messages for call in msg.get('tool_calls', [])] == ids
        assert [msg['tool_call_id'] for msg in messages if msg['role'] == 'tool'] == ids
        metadata = [msg['reasoning_details'][0]['data'] for msg in messages if msg.get('reasoning_details')]
        assert 'execution_call_ids' not in metadata[0]
        assert metadata[1]['execution_call_ids'] == [ids[1]]
        assert [item['projection']['tool_calls'][0]['id'] for item in metadata] == [ids[0], ids[0]]

        original = copy.deepcopy(messages)
        _, wire = build_request(kind, BASE, {'model': MODEL, 'messages': messages}, binding)
        assert messages == original
        if kind == 'gemini':
            parts = [part for msg in wire['contents'] for part in msg['parts']]
            calls = [part['functionCall'].get('id') for part in parts if 'functionCall' in part]
            results = [part['functionResponse'].get('id') for part in parts if 'functionResponse' in part]
            signatures = [part['thoughtSignature'] for part in parts if 'thoughtSignature' in part]
        else:
            parts = [part for msg in wire['messages'] for part in msg['content']]
            calls = [part['id'] for part in parts if part['type'] == 'tool_use']
            results = [part['tool_use_id'] for part in parts if part['type'] == 'tool_result']
            signatures = [part['signature'] for part in parts if part['type'] == 'thinking']
        assert calls == results == [provider_id, provider_id]
        assert signatures == ['first', 'second']

    changed = copy.deepcopy(reloaded)
    remapped = [msg for msg in changed if msg.get('tool_calls')][-1]
    remapped['tool_calls'][0]['id'] = 'edited'
    with pytest.raises(ValueError, match='edited|projection|mismatch'):
        build_request(kind, BASE, {'model': MODEL, 'messages': changed}, binding)
    remapped['tool_calls'][0]['id'] = ids[1]
    remapped['reasoning_details'][0]['data']['execution_call_ids'] = [ids[1], ids[1]]
    with pytest.raises(ValueError, match='execution call IDs'):
        build_request(kind, BASE, {'model': MODEL, 'messages': changed}, binding)
    assert ns['execute_tool_call'].await_count == 2
