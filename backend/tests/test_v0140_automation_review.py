"""Automation actions use the current tool catalog, expiry and Agent execution context."""

import asyncio
import json
import os
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException
from test_v0133_agent_runner import runner


@pytest.fixture
def operation(monkeypatch):
    from open_webui.utils import automations, oauth, tools

    client = SimpleNamespace(
        tool_definitions={'read': {}},
        call_tool_raw=AsyncMock(return_value={'structuredContent': {'state': 12}}),
        disconnect=AsyncMock(),
    )
    specs = [{'name': 'read'}]
    connect = AsyncMock(return_value=(client, specs))
    monkeypatch.setattr(tools, 'connect_mcp_server', connect)
    monkeypatch.setattr(tools, 'get_tools', AsyncMock(return_value={}))
    monkeypatch.setattr(oauth, 'get_system_oauth_token', AsyncMock(return_value=None))
    monkeypatch.setattr(automations.Config, 'get', AsyncMock(return_value=5))

    async def feed_run(code, *, external_lookup, **kwargs):
        return await external_lookup['call_tool']('server.read', {})

    if not os.environ.get('MONTY_BIN') and not shutil.which('monty'):
        # Minimal test environments may install the Python module without the sandbox executable.
        monty = MagicMock()
        pool = monty.return_value.__aenter__.return_value
        pool.checkout = MagicMock()
        pool.checkout.return_value.__aenter__.return_value.feed_run = feed_run
        monkeypatch.setattr(automations, 'AsyncMonty', monty)
    tool = {'namespace': 'server', 'name': 'read', 'source': {'type': 'mcp', 'name': 'read', 'server_id': 'server'}}
    action = {'code': 'await call_tool("server.read", {})', 'model_id': 'm', 'tools': [tool]}
    automation = SimpleNamespace(id='test', state={}, data={'action': action, 'triggers': []})
    monkeypatch.setattr(automations.Automations, 'get_by_id', AsyncMock(return_value=automation))
    return SimpleNamespace(
        client=client,
        specs=specs,
        request=object(),
        connect=connect,
        action=action,
        user=SimpleNamespace(model_dump=lambda: {}, timezone=None),
        automation=automation,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('removed', ['spec', 'definition', None])
async def test_mcp_action_revalidates_both_live_catalogs(operation, removed):
    from open_webui.utils.automations import execute_automation_code
    from pydantic_monty import MontyRuntimeError

    if removed == 'spec':
        operation.specs.clear()
    if removed == 'definition':
        operation.client.tool_definitions.clear()
    run = execute_automation_code(operation.request, operation.user, operation.automation, 'manual')
    if removed:
        with pytest.raises((ValueError, MontyRuntimeError), match='not available'):
            await run
        operation.client.call_tool_raw.assert_not_awaited()
    else:
        assert (await run).state == 12
        operation.client.call_tool_raw.assert_awaited_once_with('read', {})
    operation.client.disconnect.assert_awaited_once()


def run_twice(monkeypatch, between):
    """A program that calls the tool, lets `between` change things, then calls it again."""
    from open_webui.utils import automations

    async def feed_run(code, *, external_lookup, **kwargs):
        await external_lookup['call_tool']('server.read', {})
        between()
        return await external_lookup['call_tool']('server.read', {})

    monty = MagicMock()
    pool = monty.return_value.__aenter__.return_value
    pool.checkout = MagicMock()
    pool.checkout.return_value.__aenter__.return_value.feed_run = feed_run
    monkeypatch.setattr(automations, 'AsyncMonty', monty)


def revoke(operation, monkeypatch, change):
    """Apply one owner or administrator change to the live automation and settings."""
    from open_webui.utils import automations

    # Saving may normalize the model ID; that alone changes no grant.
    edited = {**operation.action, 'model_id': 'normalized'}
    edited.update(
        {
            'tools': {'tools': []},
            'code': {'code': 'pass'},
            'type': {'type': 'prompt'},
            'machine': {'machine': {'server_id': 'other'}},
        }.get(change, {})
    )
    current = SimpleNamespace(data={'action': edited})
    automations.Automations.get_by_id.return_value = None if change == 'deleted' else current
    monkeypatch.setattr(automations.Config, 'get', AsyncMock(side_effect=lambda key, *_: key != change))


CHANGES = ['tools', 'code', 'type', 'machine', 'deleted', 'automations.enable', 'automations.code.enable']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', CHANGES)
async def test_running_code_rechecks_live_grants_before_each_call(operation, monkeypatch, change):
    from open_webui.utils import automations

    # The owner edits or disables the automation after the program's first call.
    run_twice(monkeypatch, lambda: revoke(operation, monkeypatch, change))
    with pytest.raises(ValueError, match='turned off while running'):
        await automations.execute_automation_code(operation.request, operation.user, operation.automation, 'manual')
    assert operation.client.call_tool_raw.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change', CHANGES)
async def test_revocation_while_connecting_stops_the_call(operation, monkeypatch, change):
    from open_webui.utils import automations
    from pydantic_monty import MontyRuntimeError

    connected = operation.connect.return_value

    async def connect(*args):
        # The grant changes while the MCP server connects and lists its tools.
        revoke(operation, monkeypatch, change)
        return connected

    operation.connect.side_effect = connect
    with pytest.raises((ValueError, MontyRuntimeError), match='turned off while running'):
        await automations.execute_automation_code(operation.request, operation.user, operation.automation, 'manual')
    operation.client.call_tool_raw.assert_not_awaited()
    operation.client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_running_code_keeps_calling_when_only_the_model_id_was_normalized(operation, monkeypatch):
    from open_webui.utils import automations

    run_twice(monkeypatch, lambda: revoke(operation, monkeypatch, 'model_id'))
    run = automations.execute_automation_code(operation.request, operation.user, operation.automation, 'manual')
    assert (await run).state == 12
    assert operation.client.call_tool_raw.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('existing', [False, True])
async def test_editor_does_not_grant_a_hidden_mcp_tool(operation, existing):
    from open_webui.utils.automations import get_automation_tools

    operation.specs.clear()
    saved = operation.action['tools'] if existing else []
    with pytest.raises(ValueError, match='No tool'):
        await get_automation_tools(operation.action['code'], None, saved, operation.request, operation.user)
    operation.client.disconnect.assert_awaited_once()
    operation.client.call_tool_raw.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'name,native,required', [('ask_user', False, False), ('edit', False, True), ('edit', True, False)]
)
async def test_unattended_agent_fails_without_publishing_pending_cards(monkeypatch, name, native, required):
    from open_webui.utils.agents import output

    monkeypatch.setattr(output, 'get_redis_client', lambda **_: None)
    monkeypatch.setattr(output, 'requires_tool_approval', AsyncMock(return_value=required))
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(output.Chats, 'get_agent_approval_output', read)
    metadata = {'automation_id': 'run', 'chat_id': 'chat', 'message_id': 'msg', 'task_id': 'task'}
    out = output.Output(metadata, None, lambda: None, {})
    out.native_auto = native
    out.state = {'provider': 'codex', 'cwd': '/work'}
    out.flush = AsyncMock()
    with pytest.raises(ValueError, match='[Aa]utomation'):
        await out.approve(name, {}, {})
    read.assert_not_awaited()
    assert not any(i['status'] == 'pending' for i in out.items)


@pytest.mark.asyncio
async def test_unattended_agent_can_still_run_noninteractive_tools(monkeypatch):
    from open_webui.utils.agents import output

    monkeypatch.setattr(output, 'get_redis_client', lambda **_: None)
    monkeypatch.setattr(output, 'requires_tool_approval', AsyncMock(return_value=False))
    out = output.Output({'automation_id': 'run'}, None, lambda: None, {})
    out.state = {'provider': 'codex', 'cwd': '/work'}
    out.flush = AsyncMock()
    assert await out.approve('read', {}, {}) == {'action': 'approve'}


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', [True, False])
@pytest.mark.parametrize('expires_at', [10, 30, None])
async def test_manual_run_expiry_precedes_all_effects(monkeypatch, owner, expires_at):
    from open_webui.routers import automations as api

    action = {'type': 'prompt', 'prompt': 'test'}
    row = SimpleNamespace(id='a', name='test', user_id='owner', expires_at=expires_at, data={'action': action})
    monkeypatch.setattr(api, 'time', SimpleNamespace(time_ns=lambda: 20))
    monkeypatch.setattr(api, 'check_automations_permission', AsyncMock())
    monkeypatch.setattr(api, 'get_accessible_automation', AsyncMock(return_value=row))
    monkeypatch.setattr(api.Automations, 'update_last_run_at', AsyncMock(return_value=row))
    monkeypatch.setattr(api, 'asyncio', SimpleNamespace(create_task=Mock()))
    monkeypatch.setattr(api, 'execute_automation', Mock())
    monkeypatch.setattr(api, 'publish_event', AsyncMock())
    monkeypatch.setattr(api, 'enrich_automation', AsyncMock(return_value=row))
    user = SimpleNamespace(id='owner' if owner else 'writer')
    request = SimpleNamespace(app=object())
    run = api.run_automation_by_id(request, 'a', user=user, db=None)
    if expires_at == 10 and not owner:
        with pytest.raises(HTTPException) as error:
            await run
        assert error.value.status_code == 409 and 'expired' in error.value.detail
        api.Automations.update_last_run_at.assert_not_awaited()
        api.execute_automation.assert_not_called()
        api.publish_event.assert_not_awaited()
    else:
        assert await run is row
        api.execute_automation.assert_called_once_with(request.app, row, None, requested_by=user.id)
        api.publish_event.assert_awaited_once()
    api.get_accessible_automation.assert_awaited_once_with('a', user, 'write', None)


@pytest.mark.asyncio
@pytest.mark.parametrize('trigger', ['manual', 'schedule', 'webhook'])
async def test_expiry_while_queued_blocks_the_action(monkeypatch, trigger):
    from open_webui.utils import automations as jobs

    row = SimpleNamespace(id='test', user_id='owner', expires_at=20)
    clock = SimpleNamespace(time_ns=Mock(return_value=10))
    monkeypatch.setattr(jobs, 'time', clock)
    monkeypatch.setattr(jobs.Config, 'get', AsyncMock(return_value=1))
    monkeypatch.setattr(jobs.Automations, 'get_by_id', AsyncMock(return_value=row))
    monkeypatch.setattr(jobs, '_record_run', AsyncMock())
    monkeypatch.setattr(jobs.Users, 'get_user_by_id', AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, '_run_semaphore', asyncio.Semaphore(0))
    task = asyncio.create_task(jobs.execute_automation(object(), row, trigger=trigger))
    await asyncio.sleep(0)
    assert not task.done()
    clock.time_ns.return_value = 30
    jobs._run_semaphore.release()
    await task
    jobs.Users.get_user_by_id.assert_not_awaited()
    jobs._record_run.assert_awaited_once()
    assert 'expired' in jobs._record_run.await_args.kwargs['error']


@pytest.mark.asyncio
@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('nested,key', [(True, 'machine'), (True, 'terminal'), (False, 'terminal'), (False, 'machine')])
async def test_automation_reference_migration(tmp_path, monkeypatch, batch, nested, key):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models.automations import Automation
    from open_webui.models.users import User
    from open_webui.utils.agents import references
    from open_webui.utils.agents.session import model_id, legacy_model_id

    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "refs.db").as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(references, 'get_async_db', sessions)
    agent = {'terminal_id': 'term', 'provider': 'codex', 'model': 'gpt.6'}
    new, old = model_id(agent), legacy_model_id(agent)
    missing = 'agent:term:codex:absent'
    catalog = [{'id': new, 'agent': agent, 'legacy_id': old}]

    def data(ref=old, cwd='/w', server='term'):
        action = {'type': 'prompt', 'prompt': 'keep', 'model_id': ref, key: {'server_id': server, 'cwd': cwd}}
        return {'action': action, 'triggers': []} if nested else action

    rows = {
        'ok': data(),
        'stale': data('changed'),
        'other': data(),
        'cwd': data(cwd='/elsewhere'),
        'machine': data(server='other'),
        'missing': data(missing),
    }
    try:
        async with engine.begin() as conn:
            for table in (User, Automation):
                await conn.run_sync(table.__table__.create)
        async with sessions() as db:
            db.add(User(id='owner', name='test', role='user'))
            for name, values in rows.items():
                meta = {'keep': True}
                if name == 'ok':
                    meta['agent_model_needs_rebind'] = True
                db.add(
                    Automation(
                        id=name,
                        user_id='other' if name == 'other' else 'owner',
                        created_at=1,
                        updated_at=1,
                        name=name,
                        data=values,
                        meta=meta,
                    )
                )
            await db.commit()
        for _ in range(2):
            if batch:
                await references.migrate_model_references(SimpleNamespace(id='owner'), 'term', catalog, cwd='/w')
            else:
                for name in rows:
                    ids = (missing, None) if name == 'missing' else (old, new)
                    await references.migrate_automation_reference('owner', name, 'term', '/w', *ids)
        async with sessions() as db:
            for name, values in rows.items():
                row = await db.get(Automation, name)
                assert row.data == (data(new) if name == 'ok' else values)
                expected = {'keep': True}
                if name == 'missing':
                    expected['agent_model_needs_rebind'] = True
                assert row.meta == expected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_mcp_denial_interrupts_unattended_provider_and_confirms_stop(monkeypatch, runner):
    from open_webui.routers import mcp
    from open_webui.utils import middleware
    from open_webui.utils.agents import output
    from test_v0133_agent_runner import install_run

    metadata = {**runner.record, 'automation_id': 'auto', 'initial_machine_cwd': '/work'}
    monkeypatch.setattr(output, 'get_redis_client', lambda **_: None)
    monkeypatch.setattr(output.Chats, 'get_agent_approval_output', AsyncMock(return_value=None))
    runner.output = output.Output(metadata, None, lambda: None, {})
    runner.output.flush = AsyncMock()
    request = SimpleNamespace(
        json=AsyncMock(return_value={'id': 1, 'method': 'tools/call', 'params': {'name': 'edit'}})
    )
    user = SimpleNamespace(id='author')
    client = SimpleNamespace(disconnect=AsyncMock())
    monkeypatch.setattr(mcp, 'authorize_turn', AsyncMock(side_effect=lambda key, *_: mcp.turns[key]))
    monkeypatch.setattr(
        mcp, 'build_tools', AsyncMock(return_value=({'tools': {'edit': {}}}, {'__event_call__': None}, [client]))
    )
    monkeypatch.setattr(middleware, 'execute_tool_call', AsyncMock(side_effect=middleware.ToolApprovalRequired()))
    stopped = asyncio.Event()

    async def provider(*args):
        try:
            key = args[4]['mcp_servers'][0]['path'].split('turn=')[1]
            await mcp.handle_tools(request, key, user)
            await asyncio.Future()
        finally:
            stopped.set()

    install_run(runner, provider, execution=runner.record)
    runner.namespace.update(
        asyncio=asyncio,
        secrets=__import__('secrets'),
        get_tunnel=AsyncMock(return_value=SimpleNamespace(id='tunnel', url='url', token='token')),
    )
    agent = {'provider': 'codex', 'terminal_id': 'terminal', 'model': 'agent-model'}
    with pytest.raises(ValueError, match='[Aa]utomation'):
        await asyncio.wait_for(runner.namespace['run'](request, {}, user, metadata, {'agent': agent}), 2)
    assert stopped.is_set()
    client.disconnect.assert_awaited_once()
    middleware.execute_tool_call.assert_awaited_once()
    output.Chats.get_agent_approval_output.assert_not_awaited()
    runner.namespace['confirm_remote_completion'].assert_awaited_once_with(
        runner.transport, runner.output, metadata, succeeded=False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('trigger', ['manual', 'schedule', 'webhook'])
async def test_queued_automation_cannot_use_a_superseded_action(monkeypatch, trigger):
    from open_webui.utils import automations as jobs

    def snapshot(tools):
        action = {'type': 'code', 'model_id': 'm', 'tools': tools}
        return SimpleNamespace(id='a', user_id='owner', expires_at=None, data={'action': action})

    monkeypatch.setattr(jobs.Automations, 'get_by_id', AsyncMock(return_value=snapshot([])))
    monkeypatch.setattr(jobs, '_record_run', AsyncMock())
    monkeypatch.setattr(jobs.Users, 'get_user_by_id', AsyncMock(return_value=None))
    await jobs._execute_automation(object(), snapshot([{'name': 'send'}]), trigger=trigger)
    jobs.Users.get_user_by_id.assert_not_awaited()
    jobs._record_run.assert_awaited_once()
    assert 'action changed' in jobs._record_run.await_args.kwargs['error']


@pytest.mark.asyncio
@pytest.mark.parametrize('busy', ['run', 'reply', 'approval', 'directory', 'rejected', 'admitted'])
async def test_busy_automation_never_enters_the_owners_interactive_queue(monkeypatch, busy):
    from contextlib import asynccontextmanager
    from open_webui import runs
    from open_webui.models.chat_messages import ChatMessages
    from open_webui.utils import automations as jobs, subagents
    from open_webui.models.auths import Auths

    row = SimpleNamespace(
        id='a',
        user_id='owner',
        name='Job',
        folder_id=None,
        expires_at=None,
        data={
            'action': {
                'type': 'prompt',
                'model_id': 'm',
                'prompt': 'repeat',
                'target': {'new_chat': False, 'chat_id': 'chat'},
            }
        },
    )
    app = SimpleNamespace(state=SimpleNamespace(redis=None, MODELS={'m': {}}))
    chat = SimpleNamespace(
        id='chat', user_id='owner', current_message_id='reply', chat={'history': {'currentId': 'reply'}}
    )
    user = SimpleNamespace(id='owner', role='admin')
    parent = {'id': 'reply', 'role': 'assistant', 'done': busy != 'reply', 'output': []}
    if busy == 'approval':
        parent['output'].append({'type': 'function_call', 'call_id': 'pending', 'status': 'requires_approval'})

    @asynccontextmanager
    async def transaction(*args):
        yield object(), chat

    monkeypatch.setattr(jobs.Automations, 'get_by_id', AsyncMock(return_value=row))
    monkeypatch.setattr(jobs.Users, 'get_user_by_id', AsyncMock(return_value=user))
    monkeypatch.setattr(jobs.Config, 'get', AsyncMock(return_value='1h'))
    monkeypatch.setattr(
        Auths, 'get_auth_by_id', AsyncMock(return_value=SimpleNamespace(active=True, session_stamp='s'))
    )
    monkeypatch.setattr(jobs, 'create_token', Mock(return_value='token'))
    monkeypatch.setattr(jobs, 'prompt_template', AsyncMock(return_value='text'))
    monkeypatch.setattr(jobs, '_resolve_model_defaults', AsyncMock(return_value={}))
    monkeypatch.setattr(jobs, '_record_run', AsyncMock())
    monkeypatch.setattr(jobs.Chats, 'get_chat_by_id_and_user_id', AsyncMock(return_value=chat))
    monkeypatch.setattr(jobs.Chats, '_chat_transaction', transaction)
    monkeypatch.setattr(subagents, 'queue_user_message', AsyncMock(return_value=True))
    monkeypatch.setattr(runs, 'has_active_runs', AsyncMock(return_value=busy == 'run'))
    monkeypatch.setattr(ChatMessages, 'get_messages_map_by_chat_id', AsyncMock(return_value={'reply': parent}))
    monkeypatch.setattr(ChatMessages, 'upsert_message', AsyncMock())
    if busy in {'directory', 'rejected', 'admitted'}:
        from open_webui.socket.main import sio

        monkeypatch.setattr(sio, 'emit', AsyncMock())
        monkeypatch.setattr(jobs, 'validate_automation_machine', AsyncMock())
        monkeypatch.setattr(jobs, 'automation_machine_of', Mock(return_value={'server_id': 'machine'}))
        init_error = ValueError('not available') if busy == 'directory' else None
        monkeypatch.setattr(jobs, 'initialize_machine_directory', AsyncMock(side_effect=init_error))
        user.settings = SimpleNamespace(ui={'memory': False})
        monkeypatch.setattr(jobs.Chats, 'get_chat_by_id', AsyncMock(return_value=chat))

        async def reject(request, form, user):
            if busy == 'admitted':
                request.state.metadata = {'message_id': form['id']}
            raise HTTPException(403, 'not available')

        app.state.CHAT_COMPLETION_HANDLER = AsyncMock(side_effect=reject)
        pending = {'role': 'assistant', 'done': False, 'content': ''}

        @asynccontextmanager
        async def edit(chat_id, mid):
            assert chat_id == 'chat' and mid == chat.current_message_id
            yield pending

        monkeypatch.setattr(jobs.Chats, 'edit_message_output', edit)
        await jobs._execute_automation(app, row)
        jobs.initialize_machine_directory.assert_awaited_once()
        assert app.state.CHAT_COMPLETION_HANDLER.await_count == int(busy != 'directory')
        assert 'not available' in jobs._record_run.await_args.kwargs['error']
        if busy == 'admitted':
            assert not pending['done'] and 'error' not in pending
            return
        assert pending['done'] and pending['error']
        failed = chat.current_message_id
        ChatMessages.get_messages_map_by_chat_id.return_value = {failed: {**pending, 'id': failed}}
        assert await jobs._append_run_to_chat(app, 'chat', row, 'retry', 'm', 'machine', 'second', 'next') == failed
        return
    await jobs._execute_automation(app, row)
    subagents.queue_user_message.assert_not_awaited()
    ChatMessages.upsert_message.assert_not_awaited()
    jobs._record_run.assert_awaited_once()
    assert 'busy' in jobs._record_run.await_args.kwargs['error']


@pytest.mark.asyncio
async def test_running_code_cannot_write_back_over_replaced_action(monkeypatch):
    from contextlib import asynccontextmanager
    from open_webui.models import automations

    row = SimpleNamespace(user_id='owner', state='fresh', data={'action': {'code': 'replaced'}})
    session = SimpleNamespace(
        bind=SimpleNamespace(dialect=SimpleNamespace(name='sqlite')),
        execute=AsyncMock(),
        get=AsyncMock(return_value=row),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def database():
        yield session

    monkeypatch.setattr(automations, 'get_async_db_context', database)
    with pytest.raises(ValueError, match='action changed'):
        await automations.Automations.update_state_by_id('a', 'stale', expected_action={'code': 'old'})
    session.execute.assert_awaited_once()
    assert str(session.execute.await_args.args[0]) == 'BEGIN IMMEDIATE'
    assert row.state == 'fresh'
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_sqlite_action_writeback_holds_a_writer_lock_until_commit(tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models import automations
    from open_webui.models.automations import Automation

    path = tmp_path / 'conditional.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path.as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    action = {'code': 'old'}
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Automation.__table__.create)
        async with sessions() as db:
            db.add(Automation(id='a', user_id='owner', created_at=1, updated_at=1, name='job', data={'action': action}))
            await db.commit()
        monkeypatch.setattr(automations, 'get_async_db_context', sessions)
        locked = []

        @event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def compete(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith('UPDATE'):
                other = sqlite3.connect(path, timeout=0)
                try:
                    other.execute('BEGIN IMMEDIATE')
                    locked.append(False)
                except sqlite3.OperationalError as exc:
                    assert 'locked' in str(exc)
                    locked.append(True)
                finally:
                    other.close()

        await automations.Automations.update_state_by_id('a', 'state', expected_action=action)
        assert locked == [True]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cannot_run_after_collaborator_loses_write_permission(monkeypatch):
    from open_webui.utils import automations as jobs
    from open_webui.utils.access_control import automations as grants
    from open_webui.utils import access_control

    row = SimpleNamespace(id='a', user_id='owner', expires_at=None, data={'action': {'type': 'prompt'}})
    writer = SimpleNamespace(id='writer', role='user')
    monkeypatch.setattr(jobs.Automations, 'get_by_id', AsyncMock(return_value=row))
    monkeypatch.setattr(jobs.Config, 'get', AsyncMock(return_value={}))
    monkeypatch.setattr(jobs.Users, 'get_user_by_id', AsyncMock(return_value=writer))
    monkeypatch.setattr(jobs, '_record_run', AsyncMock())
    monkeypatch.setattr(grants, 'has_automation_access', AsyncMock(return_value=False))
    monkeypatch.setattr(access_control, 'has_permission', AsyncMock(return_value=True))
    await jobs._execute_automation(object(), row, requested_by=writer.id)
    grants.has_automation_access.assert_awaited_once_with(writer, row, 'write')
    jobs.Users.get_user_by_id.assert_awaited_once_with('writer')
    assert 'revoked' in jobs._record_run.await_args.kwargs['error']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['disabled', 'hooks-disabled', 'removed', 'rotated', 'paused'])
async def test_webhook_revocation_during_wait_blocks_owner_actions(monkeypatch, change):
    from open_webui.utils import automations as jobs

    def snapshot(token):
        triggers = [{'type': 'webhook', 'token': token}] if token else []
        return SimpleNamespace(
            id='a',
            user_id='owner',
            is_active=True,
            expires_at=None,
            data={'triggers': triggers, 'action': {'type': 'prompt'}},
        )

    current = snapshot('new' if change == 'rotated' else None if change == 'removed' else 'old')
    current.is_active = change != 'paused'
    flags = {'automations.enable': change != 'disabled', 'automations.webhooks.enable': change != 'hooks-disabled'}
    monkeypatch.setattr(jobs.Config, 'get', AsyncMock(side_effect=lambda k, *a: flags.get(k)))
    monkeypatch.setattr(jobs.Automations, 'get_by_id', AsyncMock(return_value=current))
    monkeypatch.setattr(jobs.Users, 'get_user_by_id', AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, '_record_run', AsyncMock())
    await jobs._execute_automation(object(), snapshot('old'), trigger='webhook')
    jobs.Users.get_user_by_id.assert_not_awaited()
    assert 'revoked' in jobs._record_run.await_args.kwargs['error']


@pytest.mark.asyncio
async def test_stale_schedule_write_cannot_restore_owner_tool_grants(monkeypatch, tmp_path):
    from open_webui.internal import db as database

    monkeypatch.setattr(database, 'DATABASE_ENABLE_SESSION_SHARING', True)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models import automations
    from open_webui.models.automations import Automation, AutomationModel

    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "schedule.db").as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    latest = {'action': {'type': 'code', 'tools': []}, 'triggers': []}
    stale = {'action': {'type': 'code', 'tools': [{'name': 'send'}]}, 'triggers': []}
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Automation.__table__.create)
        async with sessions() as db:
            row = Automation(id='a', user_id='owner', name='job', created_at=1, updated_at=1, data=stale)
            db.add(row)
            await db.commit()
            snapshot = AutomationModel.model_validate(row)
            async with sessions() as other:
                current = await other.get(Automation, 'a')
                current.data = latest
                current.updated_at = 2
                await other.commit()
            form = SimpleNamespace(
                name='edited',
                data=SimpleNamespace(model_dump=lambda: stale),
                meta={},
                folder_id=None,
                expires_at=None,
                is_active=True,
            )
            assert await automations.Automations.update_by_id('a', form, 3, db=db, expected=snapshot) is None
        async with sessions() as db:
            assert (await db.get(Automation, 'a')).data == latest
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_builtin_update_writes_only_over_the_version_it_checked(monkeypatch):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    saved = models.AutomationModel(
        id='a',
        user_id='owner',
        name='job',
        data={'triggers': [], 'action': {'type': 'prompt', 'prompt': 'p', 'model_id': 'm', 'tools': ['t']}},
        is_active=True,
        created_at=1,
        updated_at=1,
    )
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(models.Automations, 'get_by_id', AsyncMock(return_value=saved))
    # Another session replaced the action meanwhile, so the conditional write refuses.
    monkeypatch.setattr(models.Automations, 'update_by_id', AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=None))
    result = await builtin.manage_automation(
        'update', id='a', automation={'name': 'renamed'}, __request__=object(), __user__={'id': 'owner'}
    )
    assert 'changed meanwhile' in result
    assert models.Automations.update_by_id.await_args.kwargs['expected'] is saved


@pytest.mark.asyncio
@pytest.mark.parametrize('unchanged', [True, False])
async def test_builtin_create_keeps_an_automation_edited_during_its_first_run(monkeypatch, unchanged):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.routers import automations as router
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    action = {'type': 'code', 'code': 'pass', 'model_id': 'm', 'tools': []}
    created = models.AutomationModel(
        id='a',
        user_id='owner',
        name='job',
        data={'triggers': [], 'action': action},
        is_active=True,
        created_at=1,
        updated_at=1,
    )
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(router, 'check_automation_limits', AsyncMock())
    monkeypatch.setattr(builtin, '_automation_action', AsyncMock(return_value=action))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=None))
    monkeypatch.setattr(models.Automations, 'insert', AsyncMock(return_value=created))
    # The conditional delete refuses once the owner has edited the new automation.
    monkeypatch.setattr(models.Automations, 'delete', AsyncMock(return_value=unchanged))
    monkeypatch.setattr(jobs, 'execute_automation_code', AsyncMock(side_effect=ValueError('stopped')))
    result = await builtin.manage_automation(
        'create',
        automation={'name': 'job', 'action': {'type': 'code', 'code': 'pass'}},
        __request__=object(),
        __user__={'id': 'owner'},
    )
    assert models.Automations.delete.await_args.kwargs['expected'] is created
    assert ('nothing was saved' in result) is unchanged
    assert ('so it was kept' in result) is not unchanged


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [None, 'edit', 'finished', 'shared'])
async def test_conditional_delete_and_save_refuse_a_changed_automation(monkeypatch, tmp_path, change):
    from open_webui.internal import db as database

    monkeypatch.setattr(database, 'DATABASE_ENABLE_SESSION_SHARING', True)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models import automations
    from open_webui.models.access_grants import AccessGrant
    from open_webui.models.automations import Automation, AutomationModel
    from open_webui.models.notifications import Notification

    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "conditional.db").as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    data = {'action': {'type': 'code', 'tools': []}, 'triggers': []}
    try:
        async with engine.begin() as conn:
            for model in (Automation, AccessGrant, Notification):
                await conn.run_sync(model.__table__.create)
        async with sessions() as db:
            row = Automation(id='a', user_id='owner', name='job', created_at=1, updated_at=1, data=data, is_active=True)
            db.add(row)
            await db.commit()
            snapshot = AutomationModel.model_validate(row)
            async with sessions() as other:
                current = await other.get(Automation, 'a')
                if change == 'edit':
                    current.data = {**data, 'action': {**data['action'], 'code': 'pass'}}
                    current.updated_at = 2
                if change == 'finished':
                    # A code run that returned done turns it off without counting as an edit.
                    current.is_active = False
                    current.next_run_at = None
                if change == 'shared':
                    # Sharing saves grants without touching the automation's row.
                    other.add(
                        AccessGrant(
                            id='g',
                            resource_type='automation',
                            resource_id='a',
                            principal_type='user',
                            principal_id='friend',
                            permission='read',
                            created_at=1,
                        )
                    )
                await other.commit()
            form = SimpleNamespace(
                name='renamed',
                data=SimpleNamespace(model_dump=lambda: data),
                meta=None,
                folder_id=None,
                expires_at=None,
                is_active=True,
            )
            updated = await automations.Automations.update_by_id('a', form, 3, db=db, expected=snapshot)
            assert (updated is None) is (change in ('edit', 'finished'))
        async with sessions() as db:
            assert (await db.get(Automation, 'a')).is_active is (change != 'finished')
        if change != 'finished':
            async with sessions() as db:
                assert await automations.Automations.delete('a', db=db, expected=updated or snapshot) is (
                    change is None
                )
            async with sessions() as db:
                assert (await db.get(Automation, 'a') is None) is (change is None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('active,change', [(True, None), (True, 'finished'), (False, None), (False, 'edit')])
async def test_conditional_toggle_flips_only_the_version_it_checked(monkeypatch, tmp_path, active, change):
    from open_webui.internal import db as database

    monkeypatch.setattr(database, 'DATABASE_ENABLE_SESSION_SHARING', True)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models import automations
    from open_webui.models.automations import Automation, AutomationModel

    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "toggle.db").as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    data = {'action': {'type': 'code', 'tools': []}, 'triggers': [{'type': 'schedule', 'rrule': 'FREQ=DAILY'}]}
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Automation.__table__.create)
        async with sessions() as db:
            row = Automation(
                id='a', user_id='owner', name='job', created_at=1, updated_at=1, data=data, is_active=active
            )
            db.add(row)
            await db.commit()
            snapshot = AutomationModel.model_validate(row)
            async with sessions() as other:
                current = await other.get(Automation, 'a')
                if change == 'finished':
                    # A code run that returned done turns it off without counting as an edit.
                    current.is_active = False
                if change == 'edit':
                    # The owner removed the schedules of the paused automation.
                    current.data = {**data, 'triggers': []}
                    current.updated_at = 2
                await other.commit()
            toggled = await automations.Automations.toggle('a', 5, db=db, expected=snapshot)
            assert (toggled is None) is (change is not None)
        async with sessions() as db:
            stored = await db.get(Automation, 'a')
            # A pause never turns a finished run back on; a resume never revives removed schedules.
            assert stored.is_active is (not active if change is None else active and change != 'finished')
            assert stored.next_run_at == (5 if change is None and not active else None)
            assert stored.data['triggers'] == ([] if change == 'edit' else data['triggers'])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_builtin_pause_refuses_when_the_automation_changed(monkeypatch):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    saved = models.AutomationModel(
        id='a',
        user_id='owner',
        name='job',
        data={'triggers': [], 'action': {'type': 'code', 'code': 'pass', 'model_id': 'm', 'tools': []}},
        is_active=True,
        created_at=1,
        updated_at=1,
    )
    monkeypatch.setattr(models.Automations, 'get_by_id', AsyncMock(return_value=saved))
    # The conditional toggle refuses: a run finished, or the owner edited it, after the read.
    monkeypatch.setattr(models.Automations, 'toggle', AsyncMock(return_value=None))
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=None))
    result = await builtin.manage_automation(
        'update', id='a', automation={'is_active': False}, __request__=object(), __user__={'id': 'owner'}
    )
    assert 'changed meanwhile' in json.loads(result)['error']
    assert models.Automations.toggle.await_args.kwargs['expected'] is saved


@pytest.mark.asyncio
async def test_builtin_edit_with_pause_is_one_conditional_write(monkeypatch):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    def version(name, active):
        return models.AutomationModel(
            id='a',
            user_id='owner',
            name=name,
            data={'triggers': [], 'action': {'type': 'prompt', 'prompt': 'p', 'model_id': 'm', 'tools': []}},
            is_active=active,
            created_at=1,
            updated_at=1,
        )

    saved = version('job', True)
    monkeypatch.setattr(models.Automations, 'get_by_id', AsyncMock(return_value=saved))
    monkeypatch.setattr(models.Automations, 'update_by_id', AsyncMock(return_value=version('renamed', False)))
    monkeypatch.setattr(models.Automations, 'toggle', AsyncMock())
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=5))
    result = await builtin.manage_automation(
        'update',
        id='a',
        automation={'name': 'renamed', 'is_active': False},
        __request__=object(),
        __user__={'id': 'owner'},
    )
    assert json.loads(result)['is_active'] is False
    # No second write that could act on a version nobody checked.
    models.Automations.toggle.assert_not_awaited()
    form, next_run = models.Automations.update_by_id.await_args.args[1:3]
    assert form.is_active is False and next_run is None
    assert models.Automations.update_by_id.await_args.kwargs['expected'] is saved


def _paused_prompt_automation(models):
    return models.AutomationModel(
        id='a',
        user_id='owner',
        name='job',
        data={'triggers': [], 'action': {'type': 'prompt', 'prompt': 'p', 'model_id': 'm', 'tools': []}},
        is_active=False,
        created_at=1,
        updated_at=1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('active', [True, False])
async def test_builtin_edit_with_next_run_is_one_conditional_write(monkeypatch, active):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    saved = _paused_prompt_automation(models)
    written = saved.model_copy(update={'name': 'renamed', 'is_active': active})
    monkeypatch.setattr(models.Automations, 'get_by_id', AsyncMock(return_value=saved))
    monkeypatch.setattr(models.Automations, 'update_by_id', AsyncMock(return_value=written))
    for name in ('toggle', 'set_target_ref', 'update_state_by_id'):
        monkeypatch.setattr(models.Automations, name, AsyncMock())
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=5))
    monkeypatch.setattr(jobs, 'schedule_next_run_at', AsyncMock(return_value=7))
    result = await builtin.manage_automation(
        'update',
        id='a',
        automation={'name': 'renamed', 'is_active': active, 'next_run_at': '2h'},
        __request__=object(),
        __user__={'id': 'owner'},
    )
    assert json.loads(result)['is_active'] is active
    # Resuming takes effect with the asked-for next run in the same write; a pause has none. Nothing
    # is written afterwards, so a run in between sees neither a half-applied resume nor stale state.
    form, next_run = models.Automations.update_by_id.await_args.args[1:3]
    assert form.is_active is active and next_run == (7 if active else None)
    assert models.Automations.update_by_id.await_args.kwargs['expected'] is saved
    for name in ('toggle', 'set_target_ref', 'update_state_by_id'):
        getattr(models.Automations, name).assert_not_awaited()


@pytest.mark.asyncio
async def test_builtin_invalid_next_run_saves_nothing(monkeypatch):
    from open_webui.models import automations as models
    from open_webui.models import users
    from open_webui.tools import builtin
    from open_webui.utils import automations as jobs

    monkeypatch.setattr(models.Automations, 'get_by_id', AsyncMock(return_value=_paused_prompt_automation(models)))
    monkeypatch.setattr(models.Automations, 'update_by_id', AsyncMock())
    monkeypatch.setattr(users.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(timezone=None)))
    monkeypatch.setattr(jobs, 'schedule_next_run', AsyncMock(return_value=5))
    monkeypatch.setattr(jobs, 'schedule_next_run_at', AsyncMock(side_effect=ValueError('in the past')))
    result = await builtin.manage_automation(
        'update',
        id='a',
        automation={'name': 'renamed', 'is_active': True, 'next_run_at': '0s'},
        __request__=object(),
        __user__={'id': 'owner'},
    )
    assert 'Invalid next_run_at' in json.loads(result)['error']
    models.Automations.update_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_conditional_save_points_prompts_at_the_asked_chat_in_the_same_write(monkeypatch, tmp_path):
    from open_webui.internal import db as database

    monkeypatch.setattr(database, 'DATABASE_ENABLE_SESSION_SHARING', True)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from open_webui.models import automations
    from open_webui.models.automations import Automation, AutomationModel

    previous = {
        'triggers': [],
        'action': {'type': 'prompt', 'prompt': 'old', 'target': {'type': 'chat', 'new_chat': False, 'chat_id': 'old'}},
    }
    edited = {
        'triggers': [],
        'action': {'type': 'prompt', 'prompt': 'new', 'target': {'type': 'chat', 'new_chat': False, 'chat_id': None}},
    }
    engine = create_async_engine(f'sqlite+aiosqlite:///{(tmp_path / "target.db").as_posix()}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Automation.__table__.create)
        async with sessions() as db:
            row = Automation(
                id='a', user_id='owner', name='job', created_at=1, updated_at=1, data=previous, is_active=False
            )
            db.add(row)
            await db.commit()
            snapshot = AutomationModel.model_validate(row)
            form = SimpleNamespace(
                name='job',
                data=SimpleNamespace(model_dump=lambda: edited),
                meta={},
                folder_id=None,
                expires_at=None,
                is_active=True,
            )
            written = await automations.Automations.update_by_id(
                'a', form, 9, db=db, expected=snapshot, target_chat_id='asked'
            )
        assert written.is_active and written.next_run_at == 9
        assert written.data['action']['target']['chat_id'] == 'asked'
        async with sessions() as db:
            stored = await db.get(Automation, 'a')
            assert stored.is_active and stored.data['action']['target']['chat_id'] == 'asked'
            assert stored.data['action']['prompt'] == 'new'
    finally:
        await engine.dispose()
