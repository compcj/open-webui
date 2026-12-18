"""Automation actions use the current tool catalog, expiry and Agent execution context."""

import asyncio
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
    return SimpleNamespace(
        client=client,
        specs=specs,
        request=object(),
        connect=connect,
        action=action,
        user=SimpleNamespace(model_dump=lambda: {}, timezone=None),
        automation=SimpleNamespace(id='test', state={}, data={'action': action, 'triggers': []}),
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
