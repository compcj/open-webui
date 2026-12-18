"""Exercise run chat authority, author privacy and destructive operations on normalized storage."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from open_webui.models import automations, chat_messages, chats, shared_chats
from open_webui.models.access_grants import AccessGrant
from open_webui.models.automations import Automation, AutomationRun
from open_webui.models.chat_messages import ChatMessage, ChatMessages
from open_webui.models.chats import Chat, ChatForm, ChatImportForm, Chats
from open_webui.models.files import File
from open_webui.models.users import Users
from open_webui.routers import analytics, chats as routes
from test_v0134_steering import ACTOR, agent_database, event_loop_policy, steering_database


@pytest_asyncio.fixture
async def storage(steering_database, monkeypatch):
    agent_database = steering_database
    agent_database.configure(autoflush=False)
    for module in (chats, automations, shared_chats):
        monkeypatch.setattr(module, 'get_async_db_context', chat_messages.get_async_db_context)
    monkeypatch.setattr(Chats, 'has_chat_access', type(Chats).has_chat_access.__get__(Chats))
    monkeypatch.setattr(Chats, 'require_chat_creation_permission', AsyncMock())
    monkeypatch.setattr(Users, 'get_user_by_id', AsyncMock(return_value=ACTOR))
    monkeypatch.setattr(Users, 'get_users_by_user_ids', AsyncMock(return_value=[ACTOR]))
    monkeypatch.setattr(chats, 'delete_resource_comments', AsyncMock(return_value=set()))
    monkeypatch.setattr(chats, 'delete_resource_tags', AsyncMock())
    monkeypatch.setattr(chats, 'emit_changes', AsyncMock())
    async with agent_database.kw['bind'].begin() as conn:
        for model in (
            Automation,
            AutomationRun,
            AccessGrant,
            shared_chats.SharedChat,
            File,
            chats.ChatFile,
            chats.ChatToolResult,
            chats.ChatToolResultContext,
            chats.ChatToolResultSelection,
            chats.ChatContextCheckpoint,
            chats.ChatViewState,
        ):
            await conn.run_sync(model.__table__.create)
    return agent_database


async def run_chat(storage):
    from open_webui.utils.automations import _insert_run_chat

    automation = Automation(id='a', user_id=ACTOR.id, name='Job', data={}, created_at=1, updated_at=1)
    async with storage() as db:
        db.add(automation)
        await db.commit()
    return await _insert_run_chat(automation, None, 'test', 'model', None, 'prompt', 'reply')


@pytest.mark.asyncio
async def test_copying_internal_metadata_cannot_mint_a_run(storage):
    injected = {'automation_id': 'a', 'automation_chat_id': 'copied'}
    copy = await Chats.insert_new_chat('copied', ACTOR.id, ChatForm(chat={'meta': injected}), internal_meta=injected)
    assert not set(copy.meta).intersection(injected)
    assert not set(copy.chat['meta']).intersection(injected)


@pytest.mark.asyncio
async def test_only_real_run_has_live_automation_read_access(storage, monkeypatch):
    source = await run_chat(storage)
    reader = SimpleNamespace(id='grantee', role='user')
    admin = SimpleNamespace(id='admin', role='admin')
    grants = {reader.id}

    async def granted(user_id, resource_type, resource_id, permission, db):
        return (resource_type, resource_id, permission) == ('automation', 'a', 'read') and user_id in grants

    monkeypatch.setattr(chats.AccessGrants, 'has_access', granted)
    monkeypatch.setattr(chats, 'ENABLE_ADMIN_CHAT_ACCESS', False)
    # AutomationRun is written only at the end of a run.
    assert await Chats.has_chat_access(source.id, reader)
    assert not await Chats.has_chat_access(source.id, reader, permission='write')
    assert not await Chats.has_chat_access(source.id, admin)
    grants.add(admin.id)
    assert await Chats.has_chat_access(source.id, admin)
    grants.clear()
    assert not await Chats.has_chat_access(source.id, reader)
    monkeypatch.setattr(chats, 'ENABLE_ADMIN_CHAT_ACCESS', True)
    assert await Chats.has_chat_access(source.id, admin)
    assert not await Chats.has_chat_access(source.id, admin, permission='write')


@pytest.mark.asyncio
async def test_historical_automation_link_needs_exact_run_and_owner(storage, monkeypatch):
    reader = SimpleNamespace(id='grantee', role='user')
    monkeypatch.setattr(chats.AccessGrants, 'has_access', AsyncMock(return_value=True))
    source = await run_chat(storage)
    async with storage() as db:
        for name in ('legacy', 'copy', 'foreign', 'wrong'):
            db.add(
                Chat(
                    id=name,
                    user_id='other' if name == 'foreign' else ACTOR.id,
                    title=name,
                    chat={},
                    meta=source.meta if name == 'copy' else {'automation_id': 'a'},
                    created_at=1,
                    updated_at=1,
                )
            )
            if name != 'copy':
                db.add(
                    AutomationRun(
                        id=name,
                        automation_id='b' if name == 'wrong' else 'a',
                        chat_id=name,
                        status='success',
                        created_at=1,
                    )
                )
        await db.commit()
    assert await Chats.has_chat_access('legacy', reader)
    assert not await Chats.has_chat_access('foreign', reader)
    assert not await Chats.has_chat_access('wrong', reader)
    assert not await Chats.has_chat_access('copy', reader)
    assert await Chats.has_chat_access('copy', ACTOR)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['clone', 'shared', 'fork', 'import', 'update'])
async def test_chat_copies_cannot_inherit_automation(storage, monkeypatch, action):
    source = await run_chat(storage)
    monkeypatch.setattr(chats.AccessGrants, 'has_access', AsyncMock(return_value=True))
    monkeypatch.setattr(routes, 'has_active_runs', AsyncMock(return_value=False))
    monkeypatch.setattr(routes, 'publish_event', AsyncMock())
    monkeypatch.setattr(routes.Tags, 'get_tags_by_resources', AsyncMock(return_value={}))
    monkeypatch.setattr(routes.Tags, 'add_tags_to_resources', AsyncMock())
    monkeypatch.setattr(routes.SharedChats, 'get_by_id', AsyncMock(return_value=None))
    monkeypatch.setattr(routes, 'ENABLE_ADMIN_CHAT_ACCESS', True)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    async with storage() as db:
        args = dict(request=request, id=source.id, user=ACTOR, db=db)
        if action == 'fork':
            copy = await routes.fork_chat_by_id(**args)
        elif action == 'clone':
            copy = await routes.clone_chat_by_id(**args, form_data=routes.CloneForm())
        elif action == 'shared':
            copy = await routes.clone_shared_chat_by_id(**args)
        elif action == 'import':
            (copy,) = await Chats.import_chats(ACTOR.id, [ChatImportForm(chat=source.chat, meta=source.meta)], db=db)
        else:
            await Chats.insert_new_chat('fresh', ACTOR.id, ChatForm(chat={}), db=db)
            copy = await Chats.update_chat_by_id('fresh', {'meta': source.meta})
    assert 'automation_id' not in copy.meta
    assert 'automation_id' not in (copy.chat.get('meta') or {})
    assert not await Chats.has_chat_access(copy.id, SimpleNamespace(id='grantee', role='user'))
    assert await Chats.has_chat_access(source.id, SimpleNamespace(id='grantee', role='user'))


@pytest.mark.asyncio
@pytest.mark.parametrize('selector', ['chat_id', 'model_id', 'user_id'])
async def test_analytics_projects_author_private_metadata(storage, selector):
    source = await run_chat(storage)
    meta = {
        'voice': {'speech': ['private']},
        'request_context': {'messages': ['private']},
        'agent': {'session': 'secret'},
        'agent_execution': {'state': 'completed', 'output_journal': ['secret']},
        'program_calls': {'key': {'state': 'completed', 'result': 'secret'}},
        'steering_run': {'confirmed': True},
    }
    async with storage() as db:
        row = await db.get(ChatMessage, f'{source.id}-reply')
        row.meta, row.content = meta, 'visible result'
        await db.commit()
        args = dict(chat_id=None, model_id=None, user_id=None, skip=0, limit=50, start_date=None, end_date=None, db=db)
        args[selector] = {'chat_id': source.id, 'user_id': ACTOR.id, 'model_id': 'model'}[selector]
        for viewer in (SimpleNamespace(id='another', role='admin'), ACTOR):
            messages = await analytics.get_messages(**args, user=viewer)
            message = next(m for m in messages if m.id == row.id)
            assert message.content == 'visible result'
            assert message.meta == (
                dict(voice=meta['voice'], request_context=meta['request_context']) if viewer == ACTOR else None
            )
    async with storage() as db:
        assert (await db.get(ChatMessage, f'{source.id}-reply')).meta == meta


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['reply', 'prompt', 'subset', 'all-messages', 'chat', 'owner-chat', 'all', 'folder'])
async def test_active_program_blocks_deletion_and_retry_after_finish(storage, target):
    source = await run_chat(storage)
    chat_id = source.id
    async with storage() as db:
        (await db.get(Chat, chat_id)).folder_id = 'folder'
        db.add(
            Chat(id='sibling', user_id=ACTOR.id, folder_id='folder', title='Safe', chat={}, created_at=1, updated_at=1)
        )
        await db.commit()
    args = (chat_id, 'reply', ACTOR.id, 'child', 'digest')
    assert await ChatMessages.claim_program_call(*args) == {'state': 'claimed'}
    await ChatMessages.upsert_message('reply', chat_id, ACTOR.id, {'done': True})

    async def delete():
        if target == 'subset':
            return await ChatMessages.delete_message_ids_by_chat_id(chat_id, {'reply'})
        if target == 'all-messages':
            return await ChatMessages.delete_messages_by_chat_id(chat_id)
        if target == 'chat':
            return await Chats.delete_chat_by_id(chat_id)
        if target == 'owner-chat':
            return await Chats.delete_chat_by_id_and_user_id(chat_id, ACTOR.id)
        if target == 'all':
            return await Chats.delete_chats_by_user_id(ACTOR.id)
        if target == 'folder':
            return await Chats.delete_chats_by_user_id_and_folder_id(ACTOR.id, 'folder')
        return await Chats.delete_message_from_chat_by_id_and_message_id(chat_id, target)

    with pytest.raises(HTTPException) as rejected:
        await delete()
    assert rejected.value.status_code == 409
    async with storage() as db:
        assert await db.get(Chat, 'sibling')
        assert (await db.get(Chat, chat_id)).current_message_id == 'reply'
        assert await db.get(ChatMessage, f'{chat_id}-prompt')
    assert await ChatMessages.claim_program_call(*args) == {'state': 'blocked'}
    assert await ChatMessages.finish_program_call(*args, 'saved')
    assert await delete()
    async with storage() as db:
        assert not await db.get(ChatMessage, f'{chat_id}-reply')


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['reply', 'prompt', 'held', 'chat'])
async def test_queued_message_and_its_worker_survive_deletion(storage, target):
    source = await run_chat(storage)
    assert await Chats.bind_steering_task(source.id, 'reply', ACTOR.id, 'worker')
    assert await Chats.enqueue_steering(source.id, 'reply', ACTOR, {'id': 'held', 'content': 'queued'})
    with pytest.raises(HTTPException) as rejected:
        if target == 'chat':
            await Chats.delete_chat_by_id(source.id)
        else:
            await Chats.delete_message_from_chat_by_id_and_message_id(source.id, target)
    assert rejected.value.status_code == 409
    assert await ChatMessages.has_queued_message(source.id, 'reply')


@pytest.mark.asyncio
async def test_steering_without_pending_work_can_be_deleted(storage):
    source = await run_chat(storage)
    assert await Chats.bind_steering_task(source.id, 'reply', ACTOR.id, 'worker')
    with pytest.raises(HTTPException) as rejected:
        await Chats.delete_chat_by_id(source.id)
    assert rejected.value.status_code == 409
    # A stopped worker with no queued items has no work left to resume.
    assert not await Chats.confirm_steering_task(source.id, 'reply', ACTOR.id, 'worker')
    assert await Chats.delete_chat_by_id(source.id)


@pytest.mark.asyncio
async def test_deleting_chat_with_active_child_is_atomic(storage, monkeypatch):
    source = await run_chat(storage)
    async with storage() as db:
        db.add(Chat(id='parent', user_id=ACTOR.id, title='Parent', chat={}, created_at=1, updated_at=1))
        (await db.get(Chat, source.id)).meta = {'internal': True, 'parent_chat_id': 'parent'}
        await db.commit()
    args = (source.id, 'reply', ACTOR.id, 'child', 'digest')
    assert await ChatMessages.claim_program_call(*args) == {'state': 'claimed'}
    monkeypatch.setattr(routes, 'stop_item_runs', AsyncMock(return_value={'status': True}))
    monkeypatch.setattr(routes, 'publish_event', AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    async with storage() as db:
        with pytest.raises(HTTPException) as rejected:
            await routes.delete_chat_by_id(request, 'parent', ACTOR, db)
        assert rejected.value.status_code == 409
    assert await Chats.get_chat_by_id('parent')
    assert await ChatMessages.finish_program_call(*args, 'saved')
    async with storage() as db:
        assert await routes.delete_chat_by_id(request, 'parent', ACTOR, db)
    assert not await Chats.get_chat_by_id(source.id)


@pytest.mark.asyncio
async def test_unrelated_deletions_do_not_block_or_change_active_program(storage):
    source = await run_chat(storage)
    args = (source.id, 'reply', ACTOR.id, 'child', 'digest')
    assert await ChatMessages.claim_program_call(*args) == {'state': 'claimed'}
    await ChatMessages.upsert_message('other', source.id, ACTOR.id, {'role': 'user', 'content': 'other branch'})
    assert await Chats.delete_message_from_chat_by_id_and_message_id(source.id, 'other')
    assert await ChatMessages.claim_program_call(*args) == {'state': 'blocked'}
    assert await ChatMessages.finish_program_call(*args, 'finished')


@pytest.mark.asyncio
@pytest.mark.parametrize('parent', ['folder', 'note', 'user', 'scim'])
async def test_container_survives_unconfirmed_stop(storage, monkeypatch, parent):
    from open_webui import runs
    from open_webui.routers import folders, notes, users, scim

    source = await run_chat(storage)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))
    stop = AsyncMock(return_value={'status': False})
    monkeypatch.setattr(runs, 'stop_item_runs', stop)
    monkeypatch.setattr(scim, 'stop_item_runs', stop)
    monkeypatch.setattr(users, 'stop_item_runs', stop)
    monkeypatch.setattr(
        scim.Users,
        'get_scim_user_by_id',
        AsyncMock(return_value=SimpleNamespace(id=ACTOR.id, role='user', email='test@example.org')),
    )
    monkeypatch.setattr(scim, 'publish_event', AsyncMock())
    folder = SimpleNamespace(id='folder', user_id=ACTOR.id)
    note = SimpleNamespace(id='note', user_id=ACTOR.id)
    monkeypatch.setattr(folders, 'check_folders_permission', AsyncMock())
    monkeypatch.setattr(folders.Folders, 'get_folder_by_id_and_user_id', AsyncMock(return_value=folder))
    monkeypatch.setattr(
        folders.Folders, 'get_folder_ids_by_id_and_user_id_in_subtree', AsyncMock(return_value=[folder.id])
    )
    monkeypatch.setattr(
        folders.Tasks, 'delete_tasks_by_folder_ids', AsyncMock(side_effect=AssertionError('premature cleanup'))
    )
    monkeypatch.setattr(folders.Folders, 'get_folders_by_parent_id_and_user_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(folders.Folders, 'delete_folder_by_id_and_user_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(folders, 'publish_event', AsyncMock())
    monkeypatch.setattr(folders, 'has_permission', AsyncMock(return_value=True))
    monkeypatch.setattr(folders.Config, 'get', AsyncMock(return_value={}))
    monkeypatch.setattr(notes, 'check_notes_access', AsyncMock())
    monkeypatch.setattr(notes.Notes, 'get_note_by_id', AsyncMock(return_value=note))
    monkeypatch.setattr(notes.Notes, 'get_notes_by_folder_id_and_user_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(notes.Notes, 'delete_note_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(notes, 'publish_event', AsyncMock())
    monkeypatch.setattr(notes, 'close_note', AsyncMock())
    monkeypatch.setattr(users.Users, 'get_first_user', AsyncMock(return_value=None))
    monkeypatch.setattr(users.Auths, 'delete_auth_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(users, 'publish_event', AsyncMock())
    async with storage() as db:
        chat = await db.get(Chat, source.id)
        if parent == 'note':
            chat.meta = {'type': 'note', 'note_id': 'note', 'internal': True}
        else:
            chat.folder_id = 'folder'
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            if parent == 'folder':
                await folders.delete_folder_by_id(request, 'folder', True, ACTOR, db)
            elif parent == 'note':
                await notes.delete_note_by_id(request, 'note', ACTOR, db)
            elif parent == 'scim':
                await scim.delete_user(ACTOR.id, request, True, db)
            else:
                await users.delete_user_by_id(request, ACTOR.id, SimpleNamespace(id='admin', role='admin'), db)
        assert exc.value.status_code == 409
        stop.assert_awaited_once_with(None, source.id)
        folders.Tasks.delete_tasks_by_folder_ids.assert_not_awaited()
        folders.Folders.delete_folder_by_id_and_user_id.assert_not_awaited()
        notes.Notes.delete_note_by_id.assert_not_awaited()
        users.Auths.delete_auth_by_id.assert_not_awaited()
        assert await db.get(Chat, source.id, populate_existing=True)


@pytest.mark.asyncio
async def test_bulk_clear_never_includes_a_new_unstopped_chat(storage, monkeypatch):
    source = await run_chat(storage)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(redis=None)))

    async def stop(redis, chat_id):
        assert chat_id == source.id
        async with storage() as second:
            second.add(
                Chat(id='fresh', user_id=ACTOR.id, title='Concurrent', chat={}, meta={}, updated_at=1, created_at=1)
            )
            await second.commit()
        return {'status': True}

    monkeypatch.setattr(routes, 'stop_item_runs', stop)
    monkeypatch.setattr(routes, 'publish_event', AsyncMock())
    async with storage() as db:
        with pytest.raises(HTTPException) as exc:
            await routes.delete_all_user_chats(request, ACTOR, db)
        assert exc.value.status_code == 409
        assert await db.get(Chat, 'fresh')
        assert await db.get(Chat, source.id)


@pytest.mark.asyncio
async def test_timer_context_stays_server_only_on_read_and_import(storage):
    chat = await run_chat(storage)
    private = {
        'run': {'variables': {'private': 'secret'}, 'session_id': 's', 'chat_context': {'tool_ids': ['t']}},
        'timer_claim_id': 'worker',
    }
    chat.meta = {'internal': True, 'type': 'timer', **private}
    for actor in [None, 'other-admin', ACTOR.id]:
        data = routes.chat_response_for_user(chat, actor)
        assert not set(private).intersection(data.meta)
    assert chat.meta['run'] == private['run']
    async with storage() as db:
        (duplicate,) = await Chats.import_chats(ACTOR.id, [ChatImportForm(chat=chat.chat, meta=chat.meta)], db=db)
        assert not set(private).intersection(duplicate.meta)


@pytest.mark.asyncio
async def test_deleting_chat_removes_only_its_live_sharing_grants(storage):
    chat = await run_chat(storage)
    async with storage() as db:
        for kind in ['shared_chat', 'folder']:
            db.add(
                AccessGrant(
                    id=kind,
                    resource_type=kind,
                    resource_id=chat.id,
                    principal_type='user',
                    principal_id='reader',
                    permission='write',
                    created_at=1,
                )
            )
        await db.commit()
    assert await Chats.delete_chat_by_id(chat.id)
    async with storage() as db:
        assert not await db.get(AccessGrant, 'shared_chat')
        assert await db.get(AccessGrant, 'folder')
