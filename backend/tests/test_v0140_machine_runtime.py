"""Machine isolation and the once-only native Agent control paths."""

import asyncio
import json
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from test_auth_revocation import load_functions
from open_webui.utils.machines import get_machine_agents_md, machine_id_of


@pytest.mark.parametrize('enabled,workers,allowed', [(None, 1, False), ('true', 2, False), ('true', 1, True)])
def test_local_machine_needs_environment_opt_in_and_one_worker(monkeypatch, enabled, workers, allowed):
    env = ModuleType('open_webui.env')
    env.UVICORN_WORKERS = workers
    monkeypatch.setitem(sys.modules, env.__name__, env)
    monkeypatch.delenv('ENABLE_LOCAL_MACHINE', raising=False)
    if enabled:
        monkeypatch.setenv('ENABLE_LOCAL_MACHINE', enabled)
    ns = load_functions('utils/machines/managed.py', {'local_enabled'}, {'os': os})
    assert ns['local_enabled']() is allowed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'project,expected',
    [('folder', '# AGENTS.md\n\nfolder'), (None, '# CLAUDE.md\n\nfallback'), ('中' * 11000, None)],
    ids=['project', 'claude', 'size-limit'],
)
async def test_machine_instructions_use_folder_fallback_with_shared_byte_limit(monkeypatch, project, expected):
    read = AsyncMock(
        side_effect=[{'home': '/home/me'}, {'content': 'home'}, {'content': project}, {'content': 'fallback'}]
    )
    monkeypatch.setitem(get_machine_agents_md.__globals__, 'get_machine_json', read)
    monkeypatch.setitem(
        get_machine_agents_md.__globals__, 'get_chat_folder_directory', AsyncMock(return_value='/project')
    )
    result = await get_machine_agents_md(None, None, {'machine_id': 'host', 'chat_id': 'chat'})
    assert result == '# AGENTS.md\n\nhome' + ('\n\n' + expected if expected else '')
    assert read.await_count == (3 if project else 4)
    assert read.await_args_list[2].args[3] == '/files/read?path=%2Fproject%2FAGENTS.md'


def test_current_machine_selection_wins_even_when_cleared():
    assert machine_id_of({'terminal_id': 'old'}) == 'old'
    assert machine_id_of({'machine_id': None, 'terminal_id': 'old'}) is None


@pytest.mark.asyncio
async def test_agent_control_claims_once_and_never_retries_an_ambiguous_send():
    async def stop(*_):
        raise asyncio.CancelledError

    for failed in (True, False):
        chats = SimpleNamespace(
            claim_agent_steering=AsyncMock(return_value={'id': 'text', 'content': 'please wait'}),
            settle_agent_steering=AsyncMock(side_effect=stop),
        )
        ns = load_functions(
            'utils/agents/runner.py',
            {'steer_queued_messages'},
            {'asyncio': asyncio, 'Chats': chats, 'log': __import__('logging').getLogger(__name__)},
        )
        output = SimpleNamespace(
            metadata={'chat_id': 'chat', 'message_id': 'reply', 'task_id': 'run'},
            user=SimpleNamespace(id='actor'),
            can_steer=lambda: True,
            steer=AsyncMock(side_effect=TimeoutError() if failed else None),
        )
        transport = SimpleNamespace(authorize_input=AsyncMock())
        with pytest.raises(asyncio.CancelledError):
            await ns['steer_queued_messages'](output, transport)
        transport.authorize_input.assert_awaited_once()
        chats.claim_agent_steering.assert_awaited_once_with('chat', 'reply', 'actor', 'run')
        output.steer.assert_awaited_once_with('please wait')
        chats.settle_agent_steering.assert_awaited_once_with(
            'chat', 'reply', 'actor', 'run', 'text', 'uncertain' if failed else 'delivered'
        )


@pytest.fixture
def bridge(monkeypatch):
    chats = ModuleType('open_webui.models.chats')
    chats.Chats = SimpleNamespace(
        get_agent_execution=AsyncMock(return_value={'state': 'running', 'task_id': 'run', 'user_id': 'actor'})
    )
    monkeypatch.setitem(sys.modules, chats.__name__, chats)
    context = {
        'metadata': {'chat_id': 'chat', 'message_id': 'reply', 'task_id': 'run', 'machine_id': 'machine'},
        'transport': SimpleNamespace(authorize_input=AsyncMock()),
        'user_id': 'actor',
        'tunnel': 'bound',
        'calls': {},
        'active': set(),
        'output': SimpleNamespace(approve=AsyncMock(return_value={'action': 'approve'}), form_data={}),
    }
    user = SimpleNamespace(id='actor')
    message = {'id': 1, 'method': 'tools/call', 'params': {'name': 'edit', 'arguments': {'path': 'file'}}}
    request = SimpleNamespace(
        state=SimpleNamespace(tunnel={'id': 'bound', 'machine_id': 'machine'}), json=AsyncMock(return_value=message)
    )
    ns = load_functions(
        'routers/mcp.py',
        {'handle_tools', 'authorize_turn', 'read_message', 'dispatch', 'reply', 'error'},
        {
            'asyncio': asyncio,
            'json': json,
            'JSONResponse': JSONResponse,
            'HTTPException': HTTPException,
            'Config': SimpleNamespace(get=AsyncMock(return_value=False)),
            'turns': {'ticket': context},
            'machine_id_of': machine_id_of,
            'uuid4': __import__('uuid').uuid4,
        },
    )
    return ns, context, user, request, chats.Chats


@pytest.mark.asyncio
async def test_mcp_off_is_independent_and_turn_requires_live_execution_and_bound_tunnel(bridge):
    ns, context, user, request, chats = bridge
    authorize = ns['authorize_turn']
    with pytest.raises(HTTPException):
        await authorize(None, user, request)
    ns['Config'].get.assert_awaited_once_with('mcp.enable', False)
    assert await authorize('ticket', user, request) is context
    with pytest.raises(HTTPException):
        await authorize('ticket', SimpleNamespace(id='outsider'), request)
    request.state.tunnel['id'] = 'another'
    with pytest.raises(HTTPException):
        await authorize('ticket', user, request)
    request.state.tunnel['id'] = 'bound'
    chats.get_agent_execution.return_value['state'] = 'stopping'
    with pytest.raises(HTTPException):
        await authorize('ticket', user, request)


@pytest.mark.asyncio
async def test_agent_mcp_approves_exactly_once_under_concurrent_retries(bridge, monkeypatch):
    ns, context, user, request, _ = bridge
    middleware = ModuleType('open_webui.utils.middleware')

    class Approval(Exception):
        pass

    middleware.ToolApprovalRequired = Approval
    middleware._is_tool_result_error = lambda value: False
    middleware.execute_tool_call = AsyncMock(side_effect=[Approval(), ({}, 'done', {}, 'mcp', False)])
    middleware.process_tool_result = AsyncMock(return_value=('done', [], []))
    monkeypatch.setitem(sys.modules, middleware.__name__, middleware)
    ns['build_tools'] = AsyncMock(return_value=({'tools': {'edit': {}}}, {'__event_call__': None}, []))
    call = ns['handle_tools']
    a, b = await asyncio.gather(call(request, 'ticket', user), call(request, 'ticket', user))
    assert a.body == b.body and b'done' in a.body
    assert middleware.execute_tool_call.await_count == 2
    assert context['output'].approve.await_count == 1
    assert context['output'].approve.await_args.kwargs['require_review'] is True
    assert ns['build_tools'].await_count == 2
    request.json.return_value['params']['arguments']['path'] = 'different'
    assert b'reused' in (await call(request, 'ticket', user)).body
    assert middleware.execute_tool_call.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'result,failed',
    [({'error': 'connection failed'}, True), (({'error': 'HTTP error 503'}, None), True), ('done', False)],
)
async def test_mcp_reports_a_failed_tool_as_an_error(bridge, monkeypatch, result, failed):
    ns, context, user, request, _ = bridge
    middleware = ModuleType('open_webui.utils.middleware')
    middleware.ToolApprovalRequired = type('Approval', (Exception,), {})
    # The real classifier, without importing the application around it.
    classify = load_functions('utils/middleware.py', {'_is_tool_result_error'}, {'Any': object, 'JSONCodec': json})
    middleware._is_tool_result_error = classify['_is_tool_result_error']
    # The executor returns a failure as its result and leaves the call's status unset.
    middleware.execute_tool_call = AsyncMock(return_value=({}, result, {}, 'mcp', False))
    # Like the real processing, an external tool's (result, headers) pair is unwrapped to its JSON text.
    middleware.process_tool_result = AsyncMock(
        side_effect=lambda request, name, value, *_: (
            json.dumps(value[0]) if isinstance(value, tuple) else value,
            [],
            [],
        )
    )
    monkeypatch.setitem(sys.modules, middleware.__name__, middleware)
    ns['build_tools'] = AsyncMock(return_value=({'tools': {'edit': {}}}, {'__event_call__': None}, []))
    body = json.loads((await ns['handle_tools'](request, 'ticket', user)).body)
    assert body['result']['isError'] is failed


@pytest.mark.asyncio
async def test_mcp_stop_while_refreshing_the_registry_blocks_a_reviewed_effect(bridge, monkeypatch):
    ns, context, user, request, chats = bridge
    middleware = ModuleType('open_webui.utils.middleware')

    class Approval(Exception):
        pass

    middleware.ToolApprovalRequired = Approval
    middleware._is_tool_result_error = lambda value: False
    middleware.execute_tool_call = AsyncMock(side_effect=Approval())
    middleware.process_tool_result = AsyncMock()
    monkeypatch.setitem(sys.modules, middleware.__name__, middleware)

    async def build(*args):
        if context['output'].approve.await_count:
            chats.get_agent_execution.return_value['stop_requested'] = True
        return {'tools': {'edit': {}}}, {'__event_call__': None}, []

    ns['build_tools'] = build
    with pytest.raises(HTTPException):
        await ns['handle_tools'](request, 'ticket', user)
    middleware.execute_tool_call.assert_awaited_once()
    context['output'].approve.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('ack', ['current', 'other'])
async def test_codex_steer_binds_the_current_turn(monkeypatch, ack):
    from open_webui.utils.agents import codex

    output = SimpleNamespace(state={}, flush=AsyncMock())

    async def finish():
        if ack == 'current':
            await output.steer('new text')
        else:
            with pytest.raises(ValueError, match='confirm'):
                await output.steer('new text')
        return {'method': 'turn/completed', 'params': {'turn': {'id': 'current'}}}

    client = SimpleNamespace(
        start=AsyncMock(),
        close=AsyncMock(),
        request=AsyncMock(side_effect=[{'thread': {'id': 'thread'}}, {'turn': {'id': 'current'}}, {'turnId': ack}]),
        events=SimpleNamespace(get=finish),
    )
    monkeypatch.setattr(codex, 'CodexAppServer', lambda _: client)
    await codex.run(None, output, 'first', [], {'model': 'model', 'cwd': '/work'})
    client.request.assert_awaited_with(
        'turn/steer',
        {'threadId': 'thread', 'expectedTurnId': 'current', 'input': [{'type': 'text', 'text': 'new text'}]},
    )


@pytest.mark.asyncio
async def test_claude_steer_waits_for_exact_user_uuid():
    from open_webui.utils.agents import claude_code

    output = SimpleNamespace(state={}, flush=AsyncMock(), text=AsyncMock())
    sent = []

    async def write(line):
        sent.append(json.loads(line))

    tasks = []

    async def frames():
        yield {'type': 'control_response', 'response': {'request_id': sent[-1]['request_id']}}
        yield {'type': 'system', 'subtype': 'init', 'session_id': 'bound'}
        yield {'type': 'assistant', 'user_message_uuids': [sent[-1]['uuid']]}
        tasks.append(asyncio.create_task(output.steer('new text')))
        await asyncio.sleep(0)
        assert sent[-1]['session_id'] == 'bound'
        yield {'type': 'result', 'session_id': 'bound', 'user_message_uuids': ['different']}
        await asyncio.sleep(0)
        assert not tasks[0].done()
        yield {'type': 'result', 'session_id': 'bound', 'user_message_uuids': [sent[-1]['uuid']]}

    await claude_code.run(SimpleNamespace(write=write, read_messages=frames), output, 'first', [], {})
    await asyncio.wait_for(tasks[0], 1)
    assert sent[-1]['uuid'] != sent[-2]['uuid']


@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [('allowed', 200), ('revoked', 403), ('path', 403), ('changed', 403)])
async def test_owui_checks_live_machine_and_endpoint_policy_before_forwarding(monkeypatch, case, expected):
    from open_webui.utils.machines import tunnel

    machine = {'id': 'box', 'url': 'https://workspace.test'}
    actor = SimpleNamespace(id='user', role='user')

    async def app(scope, receive, send):
        assert scope['state']['tunnel'] == {'id': 'session', 'user_id': 'user', 'machine_id': 'box'}
        assert scope['headers'] == [(b'content-type', b'application/json')]
        await send({'type': 'http.response.start', 'status': 200})

    mock_app = AsyncMock(side_effect=app)
    policy = {'auth.api_key.endpoint_restrictions': True, 'auth.api_key.allowed_endpoints': '/api/v1/mcp'}
    auth = load_functions(
        'utils/auth.py',
        {'check_api_key_endpoint'},
        {
            'HTTPException': HTTPException,
            'status': SimpleNamespace(HTTP_403_FORBIDDEN=403),
            'ERROR_MESSAGES': SimpleNamespace(ACCESS_PROHIBITED='forbidden'),
        },
    )
    for name, attrs in {
        'open_webui.main': {'app': mock_app},
        'open_webui.models.config': {'Config': SimpleNamespace(get_many=AsyncMock(return_value=policy))},
        'open_webui.models.auths': {
            'Auths': SimpleNamespace(
                get_auth_user_session=AsyncMock(return_value=(SimpleNamespace(active=True), actor, None))
            )
        },
        'open_webui.utils.auth': {'check_api_key_endpoint': auth['check_api_key_endpoint']},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    key = tunnel.instance_key(machine, actor.id)
    stream = tunnel.Tunnel(actor.id, key, {})
    stream.id = 'session'
    stream.send = AsyncMock()
    if case == 'changed':
        machine['url'] = 'https://replacement.test'
    resolver = AsyncMock(return_value=None if case == 'revoked' else machine)
    monkeypatch.setattr(tunnel, 'find_machine_connection', resolver)
    # The request body filled its queue and the tunnel's reader waits to add more.
    queue = asyncio.Queue(1)
    queue.put_nowait(({'type': 'data'}, b'body'))
    reader = asyncio.create_task(queue.put(({'type': 'data'}, b'more')))
    await asyncio.sleep(0)
    await stream.answer(
        {
            'stream': 'one',
            'method': 'POST',
            'path': '/api/v1/mcp-other' if case == 'path' else '/api/v1/mcp',
            'headers': [
                ['Content-Type', 'application/json'],
                ['Cookie', 'other'],
                ['Authorization', 'other'],
                ['X-API-Key', 'other'],
            ],
        },
        queue,
    )
    assert stream.send.await_args_list[0].kwargs['status'] == expected
    assert mock_app.await_count == int(expected == 200)
    # Whether answered or rejected, the reader is free to serve other streams.
    await asyncio.wait_for(reader, 1)
