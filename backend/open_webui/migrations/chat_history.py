"""Protect fork-owned rows during the upstream 5e7a2c9d4b13 conversion.

A projected chat blob can be older than the worker's durable message. Reconcile
in memory inside the upstream batch, never materializing a private journal in
chat.chat. The preflight runs before the first destructive batch, including
when resuming at d2f86c0b41ae. Already committed batches have no history.
"""

from contextlib import contextmanager
from functools import wraps

import sqlalchemy as sa
from alembic import op

REVISION = '5e7a2c9d4b13'
# These records can only be written by server workflows. A stale projected copy
# must not grant authority, resurrect a consumed queue or create a resume token.
SERVER_KEYS = {'program_calls', 'steering_run', 'steering_origin', 'agent_execution', 'agent', 'tool_budget_accounting'}


def _conflict(chat_id, message_id, field):
    raise RuntimeError(f'Chat {chat_id} message {message_id}: conflicting {field} before {REVISION}')


def _reconcile(conn, revision, chat_id, blob, current, *, apply):
    table = revision.chat_message_table
    fields = [column for column in table.c if column.name != 'data']
    rows = conn.execute(sa.select(*fields).where(table.c.chat_id == chat_id)).all()
    messages = revision._history_messages(blob)
    history = blob.get('history') if isinstance(blob.get('history'), dict) else {}
    legacy_list = not isinstance(history.get('messages'), dict)
    if legacy_list:
        # Lists only represented the open branch. Their absence of another row is
        # not evidence of deletion. Preserve all rows as the upstream list path does.
        listed = blob.get('messages')
        if isinstance(listed, list) and len(listed) != len(messages):
            _conflict(chat_id, '<invalid>', 'legacy list entry or duplicate id')
        revision._drop_saved_list_entries(chat_id, messages, {row.id: row for row in rows})
    if isinstance(history.get('messages'), dict) and len(messages) != len(history['messages']):
        _conflict(chat_id, '<invalid>', 'message shape')
    by_id = {}
    for row in rows:
        mid = row.id.removeprefix(f'{chat_id}-')
        if not mid or row.id != f'{chat_id}-{mid}':
            _conflict(chat_id, mid, 'row identity')
        by_id[mid] = row

    # Legacy deletions can leave orphaned analytics rows. Keep any row with
    # execution state, recorded output, unresolved work or a saved V2 reference,
    # together with its ancestry. Retain upstream deletion of unreferenced rows.
    keep = set(messages)
    if legacy_list:
        keep.update(by_id)
    selected = current or history.get('currentId')
    if isinstance(selected, str) and selected:
        keep.add(selected)
    # Existing V2 state can refer to rows without metadata, including user prompts.
    # Retain those referenced ids even when their stale browser projection disappeared.
    for mid, row in by_id.items():
        if row.meta or row.output or row.done is False or row.context_summary:
            keep.add(mid)
    if by_id.keys() - keep:
        for name, column in [
            ('chat_context_checkpoint', 'branch_anchor_id'),
            ('chat_tool_result', 'message_id'),
            ('chat_tool_result_context', 'branch_id'),
            ('chat_tool_result_selection', 'branch_anchor_id'),
        ]:
            if sa.inspect(conn).has_table(name):
                refs = sa.table(name, sa.column('chat_id'), sa.column(column))
                keep.update(conn.scalars(sa.select(refs.c[column]).where(refs.c.chat_id == chat_id)))
                if name == 'chat_context_checkpoint':
                    checkpoints = sa.table(name, sa.column('chat_id'), sa.column('source_refs', sa.JSON()))
                    for sources in conn.scalars(
                        sa.select(checkpoints.c.source_refs).where(checkpoints.c.chat_id == chat_id)
                    ):
                        for source in sources or []:
                            if isinstance(source, dict):
                                ref = source.get('id') or source.get('message_id')
                                if isinstance(ref, str) and ref:
                                    keep.add(ref)
    visit = list(keep)
    while visit:
        mid = visit.pop()
        parent = by_id[mid].parent_id if mid in by_id else messages.get(mid, {}).get('parentId')
        if isinstance(parent, str) and parent and parent not in keep:
            keep.add(parent)
            visit.append(parent)

    for mid in keep:
        message = messages.get(mid, {})
        row = by_id.get(mid)
        if row is None and mid not in messages:
            continue
        if message.get('id') and str(message['id']) != mid:
            _conflict(chat_id, mid, 'message identity')
        meta = message.get('meta')
        if isinstance(meta, dict):
            message['meta'] = {key: value for key, value in meta.items() if key not in SERVER_KEYS}
        if row is None:
            if isinstance(meta, dict) and any(meta.get(key) for key in SERVER_KEYS):
                _conflict(chat_id, mid, 'missing authoritative row')
            continue
        author = message.get('user') if isinstance(message.get('user'), dict) else {}
        if row.user_id and any(value and value != row.user_id for value in (message.get('user_id'), author.get('id'))):
            _conflict(chat_id, mid, 'author')
        if row.role and message.get('role') and message['role'] != row.role:
            _conflict(chat_id, mid, 'role')
        if row.output is not None and message.get('output') and row.output != message['output']:
            _conflict(chat_id, mid, 'raw output')
        if apply and row.output is None and message.get('output') is not None:
            # The upstream update keeps the existing output column even if empty.
            conn.execute(table.update().where(table.c.id == row.id).values(output=message['output']))
        saved = revision._column_message(dict(row._mapping))
        if row.content is None:
            saved.pop('content', None)
        if row.meta is not None:
            if not isinstance(row.meta, dict) or (meta is not None and not isinstance(meta, dict)):
                _conflict(chat_id, mid, 'metadata')
            saved['meta'] = {**(message.get('meta') or {}), **row.meta}
        for alias in ('parent_id', 'model_id', 'status_history', 'context_summary'):
            if revision.DB_TO_JSON_KEY_MAP[alias] in saved:
                message.pop(alias, None)
        if 'timestamp' in message:
            saved.pop('timestamp', None)
        messages[mid] = {**message, **saved}
    return {**blob, 'history': {**history, 'messages': messages}}


@contextmanager
def protect_chat_history(script):
    """Scope the guard to this Alembic script directory, without changing upstream revision files."""
    revision = script.get_revision(REVISION).module
    upgrade, move = revision.upgrade, revision._move_chat_history

    def guarded_move(conn, chat_id, owner, blob, current):
        return move(conn, chat_id, owner, _reconcile(conn, revision, chat_id, blob, current, apply=True), current)

    @wraps(upgrade)
    def guarded_upgrade():
        conn = op.get_bind()
        chat = revision.chat_table
        for batch in revision._batches(conn):
            for chat_id in batch:
                raw, current = conn.execute(
                    sa.select(chat.c.chat, chat.c.current_message_id).where(chat.c.id == chat_id)
                ).one()
                blob = revision._chat_blob(raw)
                if revision._blob_has_history(blob):
                    _reconcile(conn, revision, chat_id, blob, current, apply=False)
        upgrade()

    revision.upgrade, revision._move_chat_history = guarded_upgrade, guarded_move
    try:
        yield
    finally:
        revision.upgrade, revision._move_chat_history = upgrade, move
