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


def test_legacy_list_reconciles_idless_output_and_rejects_ambiguous_identity(database, tmp_path):
    migrate(database, 'a133d11e0001', tmp_path)
    engine = sa.create_engine(database)
    output = [{'type': 'function_call_output', 'call_id': 'old', 'output': 'only copy', 'citation_context': '[4]'}]
    legacy = [
        {'role': 'assistant', 'content': 'answer', 'output': output, 'childrenIds': ['1']},
        {'role': 'user', 'content': 'continue'},
    ]
    try:
        with engine.begin() as conn:
            chat, message = table(conn, 'chat'), table(conn, 'chat_message')
            for cid, blob in [
                ('flat', {'messages': legacy}),
                ('nested', {'history': {'messages': legacy, 'currentId': '0'}}),
            ]:
                conn.execute(
                    chat.insert().values(id=cid, title=cid, user_id='owner', chat=blob, created_at=1, updated_at=1)
                )
                conn.execute(
                    message.insert().values(
                        id=cid + '-saved',
                        chat_id=cid,
                        user_id='owner',
                        role='assistant',
                        content='answer',
                        created_at=1,
                        updated_at=1,
                        done=True,
                    )
                )
            conn.execute(
                message.insert().values(
                    id='flat-duplicate',
                    chat_id='flat',
                    user_id='owner',
                    role='assistant',
                    content='answer',
                    created_at=2,
                    updated_at=2,
                    done=True,
                )
            )
        failure = migrate(database, HEAD, tmp_path, success=False)
        assert 'ambiguous legacy' in failure.stderr
        with engine.begin() as conn:
            assert conn.scalar(sa.select(chat.c.chat).where(chat.c.id == 'flat'))['messages'] == legacy
            conn.execute(message.delete().where(message.c.id == 'flat-duplicate'))
            conn.execute(message.update().where(message.c.id == 'flat-saved').values(output=[{'output': 'conflict'}]))
        failure = migrate(database, HEAD, tmp_path, success=False)
        assert 'conflicting raw output' in failure.stderr
        with engine.begin() as conn:
            conn.execute(message.update().where(message.c.id == 'flat-saved').values(output=None))
        migrate(database, HEAD, tmp_path)
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            rows = {r.id: r for r in conn.execute(sa.select(table(conn, 'chat_message')))}
            assert len(rows) == 4
            for cid in ('flat', 'nested'):
                assert rows[cid + '-saved'].output == output
                assert rows[cid + '-1'].parent_id == 'saved'
            assert conn.scalar(sa.select(chat.c.current_message_id).where(chat.c.id == 'nested')) == 'saved'
    finally:
        engine.dispose()


def test_flat_branch_only_raw_output_requires_matching_history_identity(database, tmp_path):
    migrate(database, 'a133d11e0001', tmp_path)
    engine = sa.create_engine(database)
    raw = [{'type': 'function_call_output', 'call_id': 'old', 'output': 'raw\r\n', 'citation_context': '[4]'}]
    assistant = {'id': 'a', 'role': 'assistant', 'content': 'answer', 'parentId': 'q'}
    messages = {
        'a': assistant,
        'q': {'id': 'q', 'role': 'user', 'content': 'start', 'childrenIds': ['a', 'b']},
        'b': {**assistant, 'id': 'b', 'content': 'another branch'},
    }
    blob = {
        'history': {'currentId': 'a', 'messages': messages},
        'messages': [messages['q'], {**assistant, 'output': raw}],
    }
    try:
        with engine.begin() as conn:
            chat, row = table(conn, 'chat'), table(conn, 'chat_message')
            for cid in ('branch', 'normalized'):
                data = (
                    blob
                    if cid == 'normalized'
                    else {
                        **blob,
                        'history': {'messages': {**messages, 'a': {**assistant, 'output': [{'output': 'other'}]}}},
                    }
                )
                conn.execute(
                    chat.insert().values(id=cid, title=cid, user_id='owner', chat=data, created_at=1, updated_at=1)
                )
            conn.execute(
                row.insert().values(
                    id='normalized-a',
                    chat_id='normalized',
                    user_id='owner',
                    role='assistant',
                    content='answer',
                    done=True,
                    created_at=1,
                    updated_at=1,
                )
            )
        failure = migrate(database, HEAD, tmp_path, success=False)
        assert 'conflicting raw output' in failure.stderr
        with engine.begin() as conn:
            assert conn.scalar(sa.select(chat.c.chat).where(chat.c.id == 'normalized')) == blob
            conn.execute(chat.update().where(chat.c.id == 'branch').values(chat=blob))
        migrate(database, HEAD, tmp_path)
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            rows = {r.id: r for r in conn.execute(sa.select(table(conn, 'chat_message')))}
            assert len(rows) == 6
            for cid in ('branch', 'normalized'):
                assert rows[cid + '-a'].output == raw
                assert not rows[cid + '-b'].output
    finally:
        engine.dispose()


def test_mixed_branch_ancestry_stops_and_a_stale_list_stays_deleted(database, tmp_path):
    migrate(database, 'a133d11e0001', tmp_path)
    engine = sa.create_engine(database)
    # The previous fork deleted messages from the map and their rows but left the list.
    stale = [{'role': 'user', 'content': 'deleted question'}, {'role': 'assistant', 'content': 'deleted answer'}]

    def entry(mid, role, **parent):
        return {'id': mid, 'role': role, 'content': mid, **parent}

    chats = {
        # Rows read a -> b -> c, history c -> b -> a: each is acyclic alone.
        'c1-mixed': (
            {
                'a': entry('a', 'user', parentId='b'),
                'b': entry('b', 'assistant', parentId='c'),
                'c': entry('c', 'user'),
            },
            [('a', 'user', None), ('b', 'assistant', 'a'), ('c', 'user', 'b')],
        ),
        # A ring already in the blob must not hide a new, shorter one.
        'c2-ring': (
            {
                'a': entry('a', 'user', parentId='b'),
                'b': entry('b', 'assistant', parentId='c'),
                'c': entry('c', 'user', parentId='a'),
            },
            [('a', 'user', None), ('b', 'assistant', 'a')],
        ),
        # The revision commits parent_id before parentId; so does the comparison.
        'c3-key': (
            {'a': entry('a', 'user', parentId=None, parent_id='b'), 'b': entry('b', 'assistant')},
            [('a', 'user', None), ('b', 'assistant', 'a')],
        ),
        # A parentId that differs from the column is kept in `data` and wins when read back.
        'c4-data': (
            {'d': entry('d', 'user'), 'b': entry('b', 'assistant'), 'a': entry('a', 'user', parent_id='d')},
            [('a', 'user', None), ('b', 'assistant', 'a'), ('d', 'user', None)],
        ),
    }
    try:
        with engine.begin() as conn:
            chat, message = table(conn, 'chat'), table(conn, 'chat_message')
            blobs = {cid: {'history': {'messages': history, 'currentId': 'b'}} for cid, (history, _) in chats.items()}
            blobs['c0-stale'] = {'history': {'messages': {}}, 'messages': stale}
            # The legacy list chains d -> b -> a: a commits parent_id d but reads back parentId b.
            blobs['c4-data'] = {'messages': list(chats['c4-data'][0].values())}
            for cid, blob in blobs.items():
                conn.execute(
                    chat.insert().values(id=cid, title=cid, user_id='owner', chat=blob, created_at=1, updated_at=1)
                )
            for cid, (_, rows) in chats.items():
                for mid, role, parent in rows:
                    conn.execute(
                        message.insert().values(
                            id=f'{cid}-{mid}',
                            chat_id=cid,
                            user_id='owner',
                            role=role,
                            content=mid,
                            parent_id=parent,
                            done=True,
                            created_at=1,
                            updated_at=1,
                        )
                    )
            original_rows = stored_rows(conn, 'chat_message')
        for cid in chats:
            failure = migrate(database, HEAD, tmp_path, success=False)
            assert f'Chat {cid} message a: conflicting branch ancestry' in failure.stderr
            with engine.begin() as conn:
                assert stored_rows(conn, 'chat_message') == original_rows
                # Agree with the rows: a is the root.
                history = {
                    mid: {key: value for key, value in msg.items() if key not in ('parentId', 'parent_id')}
                    for mid, msg in chats[cid][0].items()
                }
                for mid, _, parent in chats[cid][1]:
                    history[mid]['parentId'] = parent
                conn.execute(
                    chat.update()
                    .where(chat.c.id == cid)
                    .values(chat={'history': {'messages': history, 'currentId': 'b'}})
                )
        migrate(database, HEAD, tmp_path)
        with engine.connect() as conn:
            rows = {r.id: r for r in conn.execute(sa.select(table(conn, 'chat_message')))}
            assert not [row_id for row_id in rows if row_id.startswith('c0-stale')]
            assert conn.scalar(sa.select(chat.c.chat).where(chat.c.id == 'c0-stale')) == {}
            for cid, (_, saved) in chats.items():
                assert [rows[f'{cid}-{mid}'].parent_id for mid, _, _ in saved] == [parent for _, _, parent in saved]
    finally:
        engine.dispose()
