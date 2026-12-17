"""Exercise normalized message storage and the real confirmed-exit dispatch path."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from open_webui.models import chats, chat_messages
from open_webui.models.chat_messages import ChatMessage, ChatMessages
from open_webui.models.chats import Chat, ChatForm, Chats
from test_v0134_steering import ACTOR, steering_database, agent_database, event_loop_policy


@pytest.mark.asyncio
async def test_branch_scope_and_message_storage_are_server_owned(steering_database, monkeypatch):
    monkeypatch.setattr(chats, 'get_async_db_context', chat_messages.get_async_db_context)
    monkeypatch.setattr(Chats, 'require_chat_creation_permission', AsyncMock())
    reply = {
        'id': 'r',
        'role': 'assistant',
        'done': False,
        'model': 'model',
        'content': 'partial',
        'output': [{'type': 'function_call_output', 'id': 'a', 'output': 'exact\r\n'}],
        'meta': {'steering_run': {'confirmed': True}, 'agent_execution': {'task_id': 'fake'}},
    }
    form = ChatForm(
        chat={
            'title': 'First',
            'history': {'messages': {'r': reply}, 'currentId': 'r'},
            'meta': {'citation_scope': 'fake'},
        }
    )
    new = await Chats.insert_new_chat('chat', ACTOR.id, form)
    assert new.meta['citation_scope'] == 'branch'
    old = await Chats.insert_new_chat('clone', ACTOR.id, form, branch_citations=False)
    assert 'citation_scope' not in old.meta
    updated = await Chats.update_chat_by_id(
        'chat', {'history': {'messages': {'r': {**reply, 'done': True, 'output': [], 'content': 'stale'}}}}
    )
    assert updated.chat['history']['messages']['r']['output'] == reply['output']
    async with steering_database() as db:
        chat = await db.get(Chat, 'chat')
        assert not {'messages', 'history'}.intersection(chat.chat)
        stored = await db.get(ChatMessage, 'chat-r')
        assert not stored.meta and not stored.done and stored.content == 'partial'
        assert stored.output == reply['output']
        assert chat.meta['citation_scope'] == 'branch'


@pytest.mark.asyncio
async def test_confirmed_agent_follow_up_drains_only_after_publication(steering_database, monkeypatch):
    from open_webui.utils import subagents
    from open_webui.socket.main import sio

    steering_database.configure(autoflush=False)
    handler = AsyncMock()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None, CHAT_COMPLETION_HANDLER=handler)))
    monkeypatch.setattr(subagents.Users, 'get_user_by_id', AsyncMock(return_value=ACTOR))
    monkeypatch.setattr(subagents, '_build_request', AsyncMock(return_value=SimpleNamespace(state=SimpleNamespace())))
    monkeypatch.setattr(subagents, 'has_active_runs', AsyncMock(return_value=False))
    monkeypatch.setattr(sio, 'emit', AsyncMock())
    reply = {'id': 'source', 'role': 'assistant', 'done': False, 'model': 'agent:machine:codex:model', 'content': ''}
    async with steering_database() as db:
        db.add(
            Chat(
                id='chat',
                user_id=ACTOR.id,
                title='Chat',
                chat={},
                current_message_id='source',
                created_at=1,
                updated_at=1,
            )
        )
        await db.flush()
        await ChatMessages.upsert_message('source', 'chat', ACTOR.id, reply, db=db)
        await db.commit()
    await Chats.bind_steering_task('chat', 'source', ACTOR.id, 'worker')
    execution = {
        'task_id': 'worker',
        'message_id': 'source',
        'chat_id': 'chat',
        'user_id': ACTOR.id,
        'state': 'starting',
    }
    assert await Chats.claim_agent_execution('chat', 'source', execution)
    assert await Chats.enqueue_steering(
        'chat', 'source', ACTOR, {'id': 'held', 'content': 'question', 'files': [{'id': 'file', 'type': 'doc'}]}
    )
    metadata = {
        'chat_id': 'chat',
        'message_id': 'source',
        'run_id': 'worker',
        'model_id': reply['model'],
        'machine_id': 'machine',
    }
    async with steering_database() as db:
        row = await db.get(ChatMessage, 'chat-source')
        row.done, row.content = True, 'saved'
        await db.commit()
    await subagents.process_pending_internal_messages(request, 'chat', ACTOR.id, {}, reply_id='source')
    handler.assert_not_called()
    assert await Chats.update_agent_execution(
        'chat',
        'source',
        'worker',
        state='completed',
        remote_completed=True,
        output_published=True,
        output_cursor=0,
        complete_reply=True,
    )
    await subagents.confirmed_steering_exit(request, metadata, ACTOR.id)
    handler.assert_awaited_once()
    form = handler.await_args.args[1]
    assert form['model'] == reply['model'] and form['parent_id'] == 'source' and form['machine_id'] == 'machine'
    assert form['files'] == [{'id': 'file', 'type': 'doc'}]
    async with steering_database() as db:
        row = await db.get(ChatMessage, 'chat-source')
        run = row.meta['steering_run']
        assert not run['entries'] and 'held' in run['consumed']
        assert run['dispatch']['reply'] == form['id']
        assert (await db.get(ChatMessage, 'chat-' + form['id'])).meta['steering_origin'] == 'source'
        assert not (await db.get(Chat, 'chat')).chat


@pytest.mark.asyncio
async def test_program_children_claim_before_external_effect_and_replay_once(steering_database, monkeypatch):
    import asyncio
    from open_webui.models.users import Users

    monkeypatch.setattr(Users, 'get_user_by_id', AsyncMock(return_value=ACTOR))
    monkeypatch.setattr(Chats, 'has_chat_access', AsyncMock(return_value=True))
    injected = {'program_calls': {'child': {'state': 'completed', 'result': 'client'}}}
    async with steering_database() as db:
        db.add(Chat(id='chat', user_id=ACTOR.id, title='Chat', chat={}, created_at=1, updated_at=1))
        await db.flush()
        await ChatMessages.upsert_message(
            'r', 'chat', ACTOR.id, {'role': 'assistant', 'done': False, 'meta': injected}, db=db
        )
        await db.commit()
    args = ('chat', 'r', ACTOR.id, 'child', 'digest')
    claim = ChatMessages.claim_program_call
    finish = ChatMessages.finish_program_call
    assert await claim('chat', 'r', 'other', 'child', 'digest') == {'state': 'blocked'}
    claims = await asyncio.gather(claim(*args), claim(*args))
    assert sorted(item['state'] for item in claims) == ['blocked', 'claimed']
    assert await claim(*args) == {'state': 'blocked'}
    assert not await finish(*args[:-1], 'wrong', 'wrong')
    raw = 'private\r\n\x00原文'
    assert await finish(*args, raw)
    assert not await finish(*args, 'changed')
    await ChatMessages.upsert_message('r', 'chat', ACTOR.id, {'meta': injected, 'done': True})
    assert await claim(*args) == {'state': 'completed', 'result': raw}
    assert await claim(*args[:-1], 'other') == {'state': 'blocked'}
    assert not (await ChatMessages.get_message_by_id('chat-r')).meta
    assert not (await ChatMessages.get_messages_map_by_chat_id('chat'))['r'].get('meta')
    from open_webui.models.chat_context_checkpoints import read_snapshot_in_session

    async with steering_database() as db:
        # The isolated schema contains no share tables.
        from open_webui.models import chat_context_checkpoints

        monkeypatch.setattr(
            chat_context_checkpoints,
            'Base',
            SimpleNamespace(
                metadata=SimpleNamespace(tables={'chat': Chat.__table__, 'chat_message': ChatMessage.__table__})
            ),
        )
        snapshot = await read_snapshot_in_session(db, 'chat')
        assert not snapshot['messages_map']['r'].get('meta')
    Chats.has_chat_access.return_value = False
    assert await claim(*args) == {'state': 'blocked'}
