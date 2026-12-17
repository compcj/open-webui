"""Exercise durable message reconciliation with real Alembic upgrades and isolated databases."""

import hashlib

import pytest
import sqlalchemy as sa

from test_v0122_migrations import HEAD, database, migrate, seed, stored_rows, table


def test_v0140_restart_preserves_fork_authority_and_rejects_ambiguous_source(database, tmp_path):
    migrate(database, 'a133d11e0001', tmp_path)
    engine = sa.create_engine(database)
    raw_output = [
        {
            'id': 'out',
            'type': 'function_call_output',
            'call_id': 'call',
            'output': 'raw\r\n',
            'citation_context': 'Frozen [1]',
        },
        {'id': 'out-2', 'type': 'function_call_output', 'call_id': 'call', 'output': 'different'},
        {
            'id': 'pending',
            'type': 'function_call',
            'status': 'requires_approval',
            'provider_function': {'name': 'test'},
        },
    ]
    meta = {
        'agent_execution': {
            'state': 'unconfirmed',
            'user_id': 'missing',
            'task_id': 'worker',
            'output_journal': {'frames': [{'sequence': 1, 'data': 'exact \r\n'}]},
        },
        'agent': {'signature': 'signed'},
        'steering_run': {'entries': {'pending': 'digest'}, 'confirmed': False},
        'tool_budget_accounting': {'model': {'recorded_at': 2}},
        'voice': {'speech': [{'transcript': 'private'}]},
        'request_context': {'request': 'private snapshot'},
        'task_id': 'worker',
    }
    try:
        with engine.begin() as conn:
            originals = seed(conn, auth_backfilled=True)
            chat = table(conn, 'chat')
            message = table(conn, 'chat_message')
            legacy = {
                'id': 'reply',
                'role': 'assistant',
                'user_id': 'missing',
                'content': 'stale',
                'done': True,
                'modelName': 'Display name',
                'output': [{'id': 'conflicting'}],
                'meta': {'agent': {'signature': 'stale'}},
            }
            conn.execute(
                chat.update().values(
                    chat={'history': {'messages': {'reply': legacy}, 'currentId': 'reply'}},
                    meta={'tags': ['old-tag'], 'custom': 1},
                    tasks=[{'id': 'todo'}],
                    current_message_id='reply',
                )
            )
            conn.execute(
                message.insert().values(
                    id='chat-reply',
                    chat_id='chat',
                    user_id='missing',
                    role='assistant',
                    content='saved',
                    output=raw_output,
                    meta=meta,
                    model_id='model',
                    done=False,
                    usage={'input_tokens': 7},
                    created_at=1,
                    updated_at=2,
                )
            )
            conn.execute(
                message.insert().values(
                    id='chat-pending',
                    chat_id='chat',
                    user_id='missing',
                    role='user',
                    content='held',
                    parent_id='reply',
                    meta={'status': 'pending'},
                    created_at=2,
                    updated_at=2,
                )
            )
            conn.execute(
                table(conn, 'access_grant')
                .insert()
                .values(
                    id='grant',
                    resource_type='terminal',
                    resource_id='machine',
                    principal_type='user',
                    principal_id='missing',
                    permission='read',
                    created_at=1,
                )
            )
            conn.execute(
                table(conn, 'api_key')
                .insert()
                .values(
                    id='key',
                    key='sk-synthetic-test',
                    user_id='missing',
                    created_at=1,
                    updated_at=2,
                    data={'extra': True},
                )
            )
            # The browser's map no longer contains one V2 branch or its ancestor.
            for mid, parent in [('ancestor', None), ('ref', 'ancestor'), ('stale', None)]:
                conn.execute(
                    message.insert().values(
                        id='chat-' + mid,
                        chat_id='chat',
                        user_id='missing',
                        role='user',
                        content=mid,
                        parent_id=parent,
                        done=True,
                        created_at=3,
                        updated_at=3,
                    )
                )
            selection = table(conn, 'chat_tool_result_selection')
            conn.execute(selection.update().values(branch_anchor_id='ref'))
            originals['chat_tool_result_selection'] = stored_rows(conn, 'chat_tool_result_selection')
            original_rows = stored_rows(conn, 'chat_message')
        failure = migrate(database, HEAD, tmp_path, success=False)
        assert 'Chat chat message reply: conflicting raw output' in failure.stderr
        assert 'private snapshot' not in failure.stderr
        with engine.begin() as conn:
            assert stored_rows(conn, 'chat_message') == original_rows
            blob = conn.scalar(sa.select(chat.c.chat))
            assert blob['history']['messages']['reply'] == legacy
            del blob['history']['messages']['reply']['output']
            conn.execute(chat.update().values(chat=blob))
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            current = conn.execute(sa.select(table(conn, 'chat'))).one()
            assert current.chat == {} and current.current_message_id == 'reply'
            assert current.meta == {'custom': 1} and current.todos == [{'id': 'todo'}]
            rows = {row.id: row for row in conn.execute(sa.select(table(conn, 'chat_message')))}
            assert set(rows) == {'chat-reply', 'chat-pending', 'chat-ancestor', 'chat-ref'}
            assert rows['chat-ref'].parent_id == 'ancestor'
            reply = rows['chat-reply']
            assert reply.meta == meta and 'meta' not in reply.data
            assert reply.data['modelName'] == 'Display name'
            assert reply.output == raw_output and reply.content == 'saved' and not reply.done
            assert reply.user_id == 'missing' and reply.usage == {'input_tokens': 7}
            assert rows['chat-pending'].meta == {'status': 'pending'}
            assert conn.scalar(sa.select(table(conn, 'resource_tag').c.tag_id)) == 'old-tag'
            assert conn.scalar(sa.select(table(conn, 'access_grant').c.resource_type)) == 'machine'
            key = conn.execute(sa.select(table(conn, 'api_key'))).one()
            assert key.key == hashlib.sha256(b'sk-synthetic-test').hexdigest() and key.data['extra']
            for name in [
                'chat_context_checkpoint',
                'chat_tool_result',
                'chat_tool_result_context',
                'chat_tool_result_selection',
            ]:
                assert stored_rows(conn, name) == originals[name]
            snapshot = stored_rows(conn, 'chat_message')
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            assert stored_rows(conn, 'chat_message') == snapshot
    finally:
        engine.dispose()


def test_resume_at_upstream_preconversion_and_already_normalized_head(database, tmp_path):
    # A partially migrated database can have the new data column and some
    # converted batches, while its revision still predates the move.
    migrate(database, 'd2f86c0b41ae', tmp_path)
    engine = sa.create_engine(database)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE chat_message ADD COLUMN data JSON')
            chat = table(conn, 'chat')
            message = table(conn, 'chat_message')
            for cid in ('converted', 'next'):
                payload = (
                    {}
                    if cid == 'converted'
                    else {'messages': [{'role': 'user', 'content': 'kept'}, {'role': 'assistant', 'content': 'next'}]}
                )
                conn.execute(
                    chat.insert().values(id=cid, title=cid, user_id='owner', chat=payload, created_at=1, updated_at=1)
                )
                conn.execute(
                    message.insert().values(
                        id=cid + '-saved',
                        chat_id=cid,
                        user_id='owner',
                        role='user',
                        content='kept',
                        created_at=1,
                        updated_at=1,
                        done=True,
                        data={'ui': 'untouched'} if cid == 'converted' else None,
                    )
                )
            original = stored_rows(conn, 'chat_message')[0]
        migrate(database, '3b7e1c9a5f20', tmp_path)
        with engine.connect() as conn:
            after = stored_rows(conn, 'chat_message')
            assert after[0] == original
            assert {row['id'] for row in after} == {'converted-saved', 'next-saved', 'next-1'}
            assert next(row for row in after if row['id'] == 'next-1')['parent_id'] == 'saved'
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            assert stored_rows(conn, 'chat_message') == after
            assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalars().all() == [HEAD]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    'baseline', ['a133d11e0001', '5e7a2c9d4b13', '3b7e1c9a5f20'], ids=['fork-v0134', 'official-v0135', 'official-v0140']
)
def test_populated_late_baseline_and_repeated_upgrade(database, tmp_path, baseline):
    migrate(database, baseline, tmp_path)
    engine = sa.create_engine(database)
    try:
        with engine.begin() as conn:
            chat = table(conn, 'chat')
            messages = table(conn, 'chat_message')
            normalized = 'data' in messages.c
            assert normalized == (baseline != 'a133d11e0001')
            raw = [
                {
                    'type': 'function_call_output',
                    'call_id': 'call',
                    'output': 'original\r\n数据',
                    'citation_context': '[1]',
                }
            ]
            user = {'id': 'u', 'role': 'user', 'content': 'first', 'childrenIds': ['a']}
            answer = {'id': 'a', 'role': 'assistant', 'parentId': 'u', 'content': 'answer', 'output': raw}
            settings = {'title': 'Test', 'models': ['model']}
            payload = (
                settings
                if normalized
                else {**settings, 'history': {'messages': {'u': user, 'a': answer}, 'currentId': 'a'}}
            )
            conn.execute(
                chat.insert().values(
                    id='chat',
                    title='Test',
                    user_id='owner',
                    chat=payload,
                    current_message_id='a',
                    created_at=1,
                    updated_at=1,
                )
            )
            for item in (user, answer):
                conn.execute(
                    messages.insert().values(
                        id='chat-' + item['id'],
                        chat_id='chat',
                        user_id='owner',
                        role=item['role'],
                        content=item['content'],
                        parent_id=item.get('parentId'),
                        output=item.get('output'),
                        done=True,
                        created_at=1,
                        updated_at=2,
                        **({'data': {'display': 'saved'}} if normalized else {}),
                    )
                )
            before = stored_rows(conn, 'chat_message')
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            migrated = conn.execute(sa.select(table(conn, 'chat'))).one()
            assert migrated.chat == settings and migrated.current_message_id == 'a'
            assert 'citation_scope' not in (migrated.meta or {})
            assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalars().all() == [HEAD]
            rows = conn.execute(sa.select(table(conn, 'chat_message')).order_by(messages.c.id.name)).all()
            assert [row.id for row in rows] == ['chat-a', 'chat-u']
            assert rows[0].output == raw and rows[0].parent_id == 'u'
            after = stored_rows(conn, 'chat_message')
            if normalized:
                assert after == before
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            assert stored_rows(conn, 'chat_message') == after
    finally:
        engine.dispose()
