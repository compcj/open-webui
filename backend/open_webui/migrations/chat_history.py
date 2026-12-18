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


def _cycles(parents):
    """Each parent cycle, as the ids on it."""
    seen, cycles = set(), []
    for start in parents:
        path, position = [], {}
        node = start
        while isinstance(node, str) and node in parents and node not in seen:
            seen.add(node)
            position[node] = len(path)
            path.append(node)
            node = parents[node]
        if isinstance(node, str) and node in position:
            cycles.append(path[position[node] :])
    return cycles


def _legacy_messages(revision, chat_id, blob, history, by_id):
    """Map synthetic list positions to durable row IDs before comparing either copy."""
    nested, flat = history.get('messages'), blob.get('messages')
    if nested is not None and not isinstance(nested, list):
        _conflict(chat_id, '<invalid>', 'history shape')
    if nested and flat and nested != flat:
        _conflict(chat_id, '<invalid>', 'ambiguous legacy lists')
    entries = nested or flat or []
    if not isinstance(entries, list):
        _conflict(chat_id, '<invalid>', 'legacy list shape')
    messages = revision._history_messages({'messages': entries})
    if len(messages) != len(entries):
        _conflict(chat_id, '<invalid>', 'legacy list entry or duplicate id')

    explicit = {key for key, msg in messages.items() if msg.get('id')}
    aliases = {}
    claimed = set()
    for key, msg in messages.items():
        if key in explicit:
            continue
        candidates = [
            mid
            for mid, row in by_id.items()
            if mid not in explicit and row.role == msg.get('role') and row.content == msg.get('content')
        ]
        # A position is not an identity. Never guess between identical sibling
        # messages or overwrite an unrelated row whose ID resembles a position.
        if len(candidates) > 1 or (key in by_id and candidates != [key]):
            _conflict(chat_id, key, 'ambiguous legacy identity')
        if candidates:
            mid = candidates[0]
            if mid in claimed:
                _conflict(chat_id, key, 'ambiguous legacy identity')
            claimed.add(mid)
            aliases[key] = mid

    def resolve(value):
        return aliases.get(value, value) if isinstance(value, str) else value

    remapped = {}
    for key, msg in messages.items():
        mid = resolve(key)
        if mid in remapped:
            _conflict(chat_id, key, 'ambiguous legacy identity')
        msg = {**msg, 'id': mid}
        for field in ('parentId', 'parent_id'):
            if field in msg:
                msg[field] = resolve(msg[field])
        if isinstance(msg.get('childrenIds'), list):
            msg['childrenIds'] = [resolve(child) for child in msg['childrenIds']]
        remapped[mid] = msg
    return remapped, aliases


def _restore_branch_outputs(chat_id, entries, messages, by_id):
    """A projected branch may be partial and still hold the last copy of a result."""
    if not isinstance(entries, list):
        _conflict(chat_id, '<invalid>', 'branch list shape')
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get('output'):
            continue
        mid = str(entry.get('id') or '')
        if not mid:
            candidates = {
                key
                for key, msg in messages.items()
                if msg.get('role') == entry.get('role') and msg.get('content') == entry.get('content')
            }
            candidates.update(
                key
                for key, row in by_id.items()
                if row.role == entry.get('role') and row.content == entry.get('content')
            )
            if len(candidates) != 1:
                _conflict(chat_id, '<invalid>', 'ambiguous branch identity')
            mid = candidates.pop()
        if mid not in messages and mid not in by_id:
            _conflict(chat_id, mid, 'missing branch identity')
        message = messages.get(mid, {})
        row = by_id.get(mid)
        role = message.get('role') or (row.role if row else None)
        if entry.get('role') and entry['role'] != role:
            _conflict(chat_id, mid, 'role')
        user = message.get('user') if isinstance(message.get('user'), dict) else {}
        author = (row.user_id if row else None) or message.get('user_id') or user.get('id')
        user = entry.get('user') if isinstance(entry.get('user'), dict) else {}
        if author and any(value and value != author for value in (entry.get('user_id'), user.get('id'))):
            _conflict(chat_id, mid, 'author')
        if message.get('output') and message['output'] != entry['output']:
            _conflict(chat_id, mid, 'raw output')
        # Never project authorization, private metadata or branch links from this list.
        messages[mid] = {**message, 'output': entry['output']}


def _reconcile(conn, revision, chat_id, blob, current, *, apply):
    table = revision.chat_message_table
    fields = [column for column in table.c if column.name != 'data']
    rows = conn.execute(sa.select(*fields).where(table.c.chat_id == chat_id)).all()
    if blob.get('history') and not isinstance(blob['history'], dict):
        _conflict(chat_id, '<invalid>', 'history shape')
    history = blob.get('history') or {}
    legacy_list = not isinstance(history.get('messages'), dict)
    by_id = {}
    for row in rows:
        mid = row.id.removeprefix(f'{chat_id}-')
        if not mid or row.id != f'{chat_id}-{mid}':
            _conflict(chat_id, mid, 'row identity')
        by_id[mid] = row

    if legacy_list:
        messages, aliases = _legacy_messages(revision, chat_id, blob, history, by_id)
        if isinstance(current, str):
            current = aliases.get(current, current)
        if isinstance(history.get('currentId'), str):
            history = {**history, 'currentId': aliases.get(history['currentId'], history['currentId'])}
    else:
        messages = revision._history_messages(blob)
        if len(messages) != len(history['messages']):
            _conflict(chat_id, '<invalid>', 'message shape')
        if blob.get('messages'):
            _restore_branch_outputs(chat_id, blob['messages'], messages, by_id)

    def parents(messages):
        # The parent each row's column commits, and the one the message reads back with:
        # a `parentId` that differs from the column is kept in `data`, which wins on read.
        committed = {mid: revision._message_columns(message)['parent_id'] for mid, message in messages.items()}
        read = {
            mid: message['parentId'] if 'parentId' in message else committed[mid] for mid, message in messages.items()
        }
        return committed, read

    blob_parents = parents(messages)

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
    # A row's parent wins, but a row without one keeps the blob's. Each copy can be
    # acyclic while their mixture is not: stop instead of guessing the ancestry.
    sources = (*blob_parents, {mid: row.parent_id for mid, row in by_id.items()})
    for graph in parents(messages):
        for cycle in _cycles(graph):
            if not any(all(source.get(mid) == graph[mid] for mid in cycle) for source in sources):
                _conflict(chat_id, min(cycle), 'branch ancestry')
    return {**blob, 'history': {**history, 'messages': messages}}, current


@contextmanager
def protect_chat_history(script):
    """Scope the guard to this Alembic script directory, without changing upstream revision files."""
    revision = script.get_revision(REVISION).module
    upgrade, move = revision.upgrade, revision._move_chat_history

    def guarded_move(conn, chat_id, owner, blob, current):
        reconciled, selected = _reconcile(conn, revision, chat_id, blob, current, apply=True)
        return move(conn, chat_id, owner, reconciled, selected)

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
