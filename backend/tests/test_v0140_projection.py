"""0.14 fork boundaries that must survive tool approval, reload and transport retries."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from open_webui.utils.tool_citations import limit_tool_inputs
from test_web_tool_citations import load_functions


def test_off_legacy_limit_changes_only_the_detached_copy():
    original = {
        'messages': [
            {'role': 'user', 'content': 'user input'},
            {'role': 'tool', 'content': '12345'},
            {
                'role': 'assistant',
                'output': [
                    {'type': 'function_call', 'arguments': '12345'},
                    {
                        'type': 'function_call_output',
                        'output': [
                            {'type': 'input_text', 'text': 'ABCDE'},
                            {'type': 'input_image', 'image_url': 'image-url'},
                        ],
                        'citation_context': 'frozen',
                    },
                ],
            },
        ]
    }
    projected = copy.deepcopy(original)
    limit_tool_inputs(projected, 0)
    assert projected == original
    limit_tool_inputs(projected, 3)
    assert projected['messages'][0] == original['messages'][0]
    assert projected['messages'][1]['content'].startswith('123\n')
    assert original['messages'][1]['content'] == '12345'
    call, result = projected['messages'][2]['output']
    assert call['arguments'] == '12345'
    assert result['output'][0]['text'] == 'ABC'
    assert result['output'][1]['image_url'] == 'image-url'
    assert result['citation_context'] == 'frozen'
    assert original['messages'][2]['output'][1]['output'][0]['text'] == 'ABCDE'


@pytest.mark.asyncio
async def test_saved_numbering_follows_only_the_selected_ancestry():
    def evidence(name, number):
        return {
            'document': ['First sentence.\n\nSecond sentence.'],
            'metadata': [{'source': name}],
            'citation_ids': [number],
        }

    history = {
        'parent': {'id': 'parent', 'role': 'assistant', 'content': 'response', 'sources': [evidence('a', 3)]},
        'other': {'id': 'other', 'role': 'assistant', 'content': 'sibling', 'sources': [evidence('b', 4)]},
        'user': {'id': 'user', 'role': 'user', 'parentId': 'parent', 'content': 'continue'},
    }
    ns = {
        'Chats': SimpleNamespace(get_messages_map_by_chat_id=AsyncMock(return_value=history)),
        'MESSAGE_REPLAY_KEYS': {'role', 'content'},
        'is_empty_reply': lambda msg: False,
        'filter_source_metadata': lambda meta: {},
    }
    from html import escape

    ns['escape'] = escape
    load_functions(ns, 'utils/misc.py', {'get_message_list'})
    load_functions(
        ns, 'utils/middleware.py', {'load_messages_from_db', 'get_source_context', 'get_tool_citation_source_ids'}
    )
    registry = {}
    await ns['load_messages_from_db']('chat', 'user', registry)
    assert registry == {'a': 3}
    source = {'document': ['First sentence.\n\nSecond sentence.'], 'metadata': [{'source': 'c'}]}
    rendered = ns['get_source_context']([source], registry)
    assert '[4#1]' in rendered and '[4#2]' in rendered
    assert source['document'] == ['First sentence.\n\nSecond sentence.']
    assert 'b' not in registry
    restored = ns['get_tool_citation_source_ids'](
        [], [{'type': 'function_call_output', 'citation_sources': [source]}], registry
    )
    assert restored == registry
    legacy = {'document': ['body'], 'metadata': [{'source': 'c'}]}
    assert ns['get_tool_citation_source_ids']([legacy], []) == {'c': 1}


def test_program_approval_binds_target_catalog_and_code():
    ns = {'JSONCodec': json}
    import hashlib

    ns['hashlib'] = hashlib
    load_functions(ns, 'utils/tool_permissions.py', {'tool_permission_fingerprint'})
    fingerprint = ns['tool_permission_fingerprint']
    call = {'name': 'run_program'}
    tool = {'tool_id': 'builtin:run_program'}
    meta = {'tools': {'lookup': {'tool_id': 'one', 'callable': object()}}}
    before = fingerprint(call, tool, {'code': 'return 1'}, meta)
    assert before != fingerprint(call, tool, {'code': 'return 2'}, meta)
    meta['tools']['lookup']['tool_id'] = 'two'
    assert before != fingerprint(call, tool, {'code': 'return 1'}, meta)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['ask', 'auto', 'full'])
async def test_program_runs_in_monty_and_reuses_completed_children(monkeypatch, mode):
    import hashlib
    import sys

    pytest.importorskip('pydantic_monty')
    dispatch = AsyncMock(return_value=('lookup', '{"answer":42}', None, 'builtin', False))
    process = AsyncMock(return_value=('{"answer":42}', [], []))
    ns = {
        'JSONCodec': json,
        'hashlib': hashlib,
        'Config': SimpleNamespace(get=AsyncMock(side_effect=lambda key: 8 if key.endswith('timeout') else True)),
        'UserModel': SimpleNamespace,
        'is_saved_chat_id': lambda chat: False,
        'log': __import__('logging').getLogger(__name__),
    }
    load_functions(ns, 'utils/tool_permissions.py', {'tool_permission_fingerprint'})
    load_functions(ns, 'tools/builtin.py', {'run_program'})
    monkeypatch.setitem(
        sys.modules,
        'open_webui.utils.middleware',
        SimpleNamespace(execute_tool_call=dispatch, process_tool_result=process),
    )
    monkeypatch.setitem(
        sys.modules,
        'open_webui.utils.tool_permissions',
        SimpleNamespace(ToolApprovalRequired=ValueError, tool_permission_fingerprint=ns['tool_permission_fingerprint']),
    )
    req = SimpleNamespace(state=SimpleNamespace())
    meta = {'tools': {'lookup': {'callable': object(), 'tool_id': 'catalog'}}, 'params': {'tool_approval_mode': mode}}
    code = 'data = await tools["lookup"](value=3)\nreturn data["answer"]'
    for _ in range(2):
        value = await ns['run_program'](
            code,
            req,
            {'id': 'actor'},
            __metadata__=meta,
            __program_id__='batch',
            __program_fingerprint__='approved',
        )
        assert json.loads(value).get('result') == 42, value
    dispatch.assert_awaited_once()
    assert dispatch.await_args.args[1]['params']['tool_approval_mode'] == mode
    assert dispatch.await_args.args[3]['approved'] is True
    assert dispatch.await_args.args[3]['_gemini_schema_validation']
    assert meta['params'] == {'tool_approval_mode': mode}
    assert process.await_args.kwargs['truncate'] is False
    changed = await ns['run_program'](
        code,
        req,
        {'id': 'actor'},
        __metadata__=meta,
        __program_id__='batch',
        __program_fingerprint__='changed',
    )
    assert json.loads(changed).get('result') is None
    dispatch.assert_awaited_once()
