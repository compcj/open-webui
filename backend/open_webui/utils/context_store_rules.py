"""Pure branch/source validation and atomic selection transitions for all stores.

Adapters own authentication, locking/CAS, quotas and persistence. These functions
never perform I/O and never mutate caller-owned snapshots or rows. A failed
transition returns no writes, including when final request accounting rejects it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from types import SimpleNamespace


def record(value):
    # Transitions rebind row attributes but never edit nested JSON. Copying each
    # row's batch report made every round quadratic in the size of its batches.
    return SimpleNamespace(**(value if isinstance(value, dict) else vars(value)))


def record_dict(value):
    return dict(value if isinstance(value, dict) else vars(value))


def _source_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')


def source_digest(value) -> str:
    return hashlib.sha256(_source_bytes(value)).hexdigest()


def branch_chain(messages: dict, branch_id: str) -> list[dict] | None:
    """Reject dangling parents and cycles instead of admitting a partial branch."""
    chain, seen = [], set()
    current = branch_id
    while current:
        if current in seen or current not in messages:
            return None
        seen.add(current)
        message = messages[current]
        chain.append({**message, 'id': current})
        current = message.get('parentId') or message.get('parent_id')
    return list(reversed(chain))


class _BranchSources:
    """Share ancestor hashing only within one validation of one snapshot."""

    def __init__(self, snapshot, branch_id):
        self.chain = (branch_chain(snapshot['messages_map'], branch_id) if snapshot else None) or []
        self.ranks = {message['id']: i for i, message in enumerate(self.chain)}
        self._prefixes = [hashlib.sha256(b'{"ancestors":[')]
        self._outputs = {}

    def result(self, index, output_id):
        from open_webui.utils.tool_result_sources import index_sources

        if index not in self._outputs:
            self._outputs[index] = index_sources(self.chain[index])
        return self._outputs[index].get(output_id)

    def fingerprint(self, index, identity, source_hash):
        # Match the persisted, sorted JSON exactly. Each prefix stops before the
        # originating assistant so later appends to that reply remain valid.
        while len(self._prefixes) <= index:
            i = len(self._prefixes) - 1
            message = self.chain[i]
            ancestor = {
                key: message.get(key)
                for key in ('id', 'parentId', 'parent_id', 'role', 'content', 'output', 'tool_calls', 'files')
            }
            ancestor['tool_results'] = (
                message.get('tool_results') or (message.get('meta') or {}).get('tool_results') or []
            )
            prefix = self._prefixes[-1].copy()
            if i:
                prefix.update(b',')
            prefix.update(_source_bytes(ancestor))
            self._prefixes.append(prefix)

        source = self.chain[index]
        parent = source.get('parentId') or source.get('parent_id')
        tail = _source_bytes({'parent': parent, 'source': identity, 'source_hash': source_hash})
        digest = self._prefixes[index].copy()
        digest.update(b'],')
        digest.update(tail[1:])  # Omit the opening brace of the remaining fields.
        return digest.hexdigest()


def source_state(snapshot: dict | None, descriptor: dict, branch_id: str) -> tuple[str, str] | None:
    return _source_state(_BranchSources(snapshot, branch_id), descriptor)


def _source_state(branch: _BranchSources, descriptor: dict) -> tuple[str, str] | None:
    message_id, output_id = descriptor.get('message_id'), descriptor.get('output_id')
    source_index = branch.ranks.get(message_id)
    if source_index is None or branch.chain[source_index].get('role') != 'assistant':
        return None
    result = branch.result(source_index, output_id)
    if result is None:
        return None
    item, text = result
    if text != descriptor.get('text'):
        return None
    if item.get('call_id') and item['call_id'] != descriptor.get('call_id'):
        return None
    provenance = item.get('tool_result') or item
    for key in ('batch_id', 'name', 'kind'):
        if key in provenance and provenance[key] != descriptor.get(key):
            return None
    identity = {key: descriptor[key] for key in SOURCE_KEYS}
    source_hash = source_digest(text)
    return source_hash, branch.fingerprint(source_index, identity, source_hash)


def _chain_ids(snapshot, branch_id):
    chain = branch_chain(snapshot['messages_map'], branch_id) if snapshot else None
    return [message['id'] for message in chain] if chain else []


SOURCE_KEYS = ('message_id', 'output_id', 'call_id', 'batch_id', 'name', 'kind')


def stored_source(branch, selection):
    index = branch.ranks.get(selection.message_id)
    if index is None:
        return None
    result = branch.result(index, selection.output_id)
    if result is None:
        return None
    descriptor = {key: getattr(selection, key) for key in SOURCE_KEYS}
    descriptor['text'] = result[1]
    state = _source_state(branch, descriptor)
    if state != (selection.source_hash, selection.source_fingerprint):
        return None
    return SimpleNamespace(
        **descriptor,
        id=state[1],
        result_id=selection.result_id,
        chat_id=selection.chat_id,
        source_hash=state[0],
        source_fingerprint=state[1],
    )


def source_for_descriptor(branch, chat_id, descriptor, results):
    if not isinstance(descriptor, dict) or any(
        not isinstance(descriptor.get(k), str) or not descriptor[k] for k in SOURCE_KEYS
    ):
        return None
    if not isinstance(descriptor.get('text'), str):
        return None
    state = _source_state(branch, descriptor)
    if state is None:
        return None
    result = next(
        (
            item
            for item in results
            if item['chat_id'] == chat_id
            and item['message_id'] == descriptor['message_id']
            and item['output_id'] == descriptor['output_id']
            and (item['source_hash'], item['source_fingerprint']) == state
        ),
        None,
    )
    return SimpleNamespace(
        **{key: descriptor[key] for key in (*SOURCE_KEYS, 'text')},
        id=state[1],
        result_id=result['id'] if result else None,
        chat_id=chat_id,
        source_hash=state[0],
        source_fingerprint=state[1],
    )


def effective_selections(snapshot, chat_id, model_id, branch_id, selections, contexts, *, branch=None):
    branch = branch or _BranchSources(snapshot, branch_id)
    ranks = branch.ranks
    if not ranks:
        return {}
    context_map = {item['id']: record(item) for item in contexts}
    rows = [
        (record(item), context_map.get(item.get('context_id')))
        for item in selections
        if item['chat_id'] == chat_id and item['model_id'] == model_id and item['branch_anchor_id'] in ranks
    ]
    valid = []
    for selection, context in rows:
        raw = stored_source(branch, selection)
        if raw is None:
            continue
        if selection.state not in {'pending', 'prepared'}:
            continue
        if selection.context_id is not None and (
            context is None
            or context.result_id != raw.result_id
            or context.chat_id != chat_id
            or context.model_id != model_id
            or context.branch_id not in ranks
            or ranks[context.branch_id] > ranks[selection.branch_anchor_id]
        ):
            continue
        if snapshot.get('shared_history') and context is not None and context.source_scope != 'saved_history_v1':
            # Keep the admitted identity immutable, but project the proven raw
            # source instead of exposing an old private-context summary.
            context = None
        valid.append((selection, raw, context))
    # Prepared selections outrank pending registrations even when the latter are
    # closer. A stable tie-breaker makes legacy/corrupt duplicate data harmless.
    valid.sort(
        key=lambda item: (item[0].state == 'prepared', ranks[item[0].branch_anchor_id], item[0].id), reverse=True
    )
    effective = {}
    for selection, raw, context in valid:
        effective.setdefault(raw.id, (selection, raw, context))
    return effective


def resolved_selection(selection, raw, context):
    from open_webui.utils.context_compaction_v2 import estimate_text

    fallback = selection.context_id is not None and context is None
    return {
        **record_dict(selection),
        **{
            key: getattr(raw, key)
            for key in (
                'message_id',
                'output_id',
                'call_id',
                'batch_id',
                'name',
                'kind',
                'source_hash',
                'source_fingerprint',
            )
        },
        'batch_report': (selection.batch_report or {}).get('last_tool_batch'),
        'branch_id': selection.branch_anchor_id,
        'text': context.text if context is not None else raw.text,
        **(
            {
                'context_id': None,
                'method': 'original',
                'allocation': estimate_text(raw.text),
                'processed_tokens': estimate_text(raw.text),
                'batch_report': None,
            }
            if fallback
            else {}
        ),
    }


def make_pending_selection(raw, model_id, branch_id, *, state='pending', now=time.time_ns, new_id=None):
    return SimpleNamespace(
        id=(new_id or (lambda: str(uuid.uuid4())))(),
        chat_id=raw.chat_id,
        result_id=raw.result_id,
        model_id=model_id,
        **{key: getattr(raw, key) for key in (*SOURCE_KEYS, 'source_hash', 'source_fingerprint')},
        branch_anchor_id=branch_id,
        state=state,
        context_id=None,
        method='original',
        allocation=0,
        original_tokens=0,
        processed_tokens=0,
        recorded_at=now(),
        decision_id=None,
        batch_report=None,
    )


def pending_selection_transition(
    snapshot, chat_id, model_id, branch_id, selections, contexts, results, descriptors, *, now=time.time_ns, new_id=None
):
    if not isinstance(model_id, str) or not model_id or not isinstance(descriptors, list):
        return None
    branch = _BranchSources(snapshot, branch_id)
    if not branch.chain:
        return None
    sources = [source_for_descriptor(branch, chat_id, data, results) for data in descriptors]
    if any(raw is None for raw in sources):
        return None
    effective = effective_selections(snapshot, chat_id, model_id, branch_id, selections, contexts, branch=branch)
    return [
        record_dict(make_pending_selection(raw, model_id, branch_id, now=now, new_id=new_id))
        for raw in {raw.id: raw for raw in sources}.values()
        if raw.id not in effective
    ]


def _report_ref(row, raw, context_id):
    return {
        **{key: getattr(raw, key) for key in SOURCE_KEYS},
        'result_id': raw.result_id,
        'selection_id': row.id,
        'context_id': context_id,
        'source_hash': raw.source_hash,
        'source_fingerprint': raw.source_fingerprint,
    }


def _previous_results(selections, members):
    """Recover only the original operation of each still-valid batch member.

    The row holding a decision's single report may itself have been edited out
    of the branch. Its report can still prove a sibling's operation independently.
    """

    def decision(row):
        return (
            row['chat_id'],
            row['model_id'],
            row['branch_anchor_id'],
            row['message_id'],
            row['batch_id'],
            row['decision_id'],
            row['recorded_at'],
        )

    needed = {}
    for row, raw, _ in members:
        needed.setdefault(decision(vars(row)), {})[row.id] = _report_ref(row, raw, row.context_id)
    recovered = {}
    for holder in selections:
        if not needed:
            break
        envelope = holder.get('batch_report')
        if not envelope or holder['state'] != 'prepared' or decision(holder) not in needed:
            continue
        batch = envelope.get('last_tool_batch') or {}
        if (
            envelope.get('model') != holder['model_id']
            or envelope.get('branch_id') != holder['branch_anchor_id']
            or envelope.get('recorded_at') != holder['recorded_at']
            or batch.get('decision_id') != holder['decision_id']
            or batch.get('source_message_id') != holder['message_id']
            or batch.get('batch_id') != holder['batch_id']
        ):
            continue
        # Older decisions stored a copy per row. Read each report just once.
        expected = needed.pop(decision(holder))
        for ref, result in zip(envelope.get('source_refs') or [], batch.get('results') or []):
            selection_id = result.get('selection_id')
            if (
                selection_id in expected
                and ref == expected[selection_id]
                and result.get('context_id') == ref['context_id']
                and result.get('output_id') == ref['output_id']
            ):
                recovered[selection_id] = result
    return recovered


def prepare_selection_transition(
    snapshot,
    chat_id,
    model_id,
    branch_id,
    selections,
    contexts,
    results,
    *,
    choices,
    batch_reports,
    validate=None,
    expected_sources=(),
    now=time.time_ns,
    new_id=None,
):
    if (
        not isinstance(model_id, str)
        or not model_id
        or not isinstance(choices, list)
        or not isinstance(batch_reports, list)
    ):
        return None
    new_id = new_id or (lambda: str(uuid.uuid4()))
    context_map = {item['id']: record(item) for item in contexts}
    original_rows = {item['id']: item for item in selections}
    branch = _BranchSources(snapshot, branch_id)
    if not branch.chain:
        return None
    # Validate every loaded source, including history-only sends
    # and sibling outputs omitted from this batch's choices. A new
    # original must not become a legacy baseline after its pending
    # registration was invalidated by an edit during generation.
    for expected in expected_sources:
        source = SimpleNamespace(**{**expected, 'chat_id': chat_id})
        if stored_source(branch, source) is None:
            return None
    effective = effective_selections(snapshot, chat_id, model_id, branch_id, selections, contexts, branch=branch)
    selected, newly_prepared = [], {}
    required_reports, reported_sources = set(), set()
    for choice in choices:
        if not isinstance(choice, dict):
            return None
        raw = source_for_descriptor(branch, chat_id, choice.get('descriptor'), results)
        if raw is None:
            return None
        existing = effective.get(raw.id)
        if existing and existing[0].state == 'prepared':
            selected.append(existing)
            continue
        if existing and existing[0].state == 'pending':
            required_reports.add(raw.id)
        method, context_id = choice.get('method'), choice.get('context_id')
        if method not in {'summary', 'excerpt', 'original', 'read'}:
            return None
        values = {key: choice.get(key) for key in ('allocation', 'original_tokens', 'processed_tokens')}
        if any(type(value) is not int or value < 0 for value in values.values()):
            return None
        if values['processed_tokens'] > values['allocation']:
            return None
        context = context_map.get(context_id) if context_id else None
        if method in {'summary', 'excerpt'} or (method == 'read' and context_id is not None):
            if not existing or context is None:
                return None
            if (
                (snapshot.get('shared_history') and context.source_scope != 'saved_history_v1')
                or context.result_id != raw.result_id
                or context.chat_id != chat_id
                or context.model_id != model_id
                or context.branch_id not in branch.ranks
                or context.method != method
                or context.original_tokens != values['original_tokens']
                or context.processed_tokens != values['processed_tokens']
            ):
                return None
        elif context_id is not None:
            return None
        if existing and existing[0].branch_anchor_id == branch_id:
            row = existing[0]
        else:
            row = make_pending_selection(raw, model_id, branch_id, now=now, new_id=new_id)
        row.state, row.context_id, row.method = 'prepared', context_id, method
        row.result_id = raw.result_id
        for key, value in values.items():
            setattr(row, key, value)
        row.recorded_at = now()
        row.decision_id = new_id()
        item = row, raw, context
        effective[raw.id] = item
        newly_prepared[raw.id] = item
        selected.append(item)
    # Attach reports only to batches containing newly admitted
    # versions. A retry reads the original report and timestamp.
    prepared = [item for item in effective.values() if item[0].state == 'prepared']
    by_key = {(item[1].message_id, item[1].output_id): item for item in prepared}
    for candidate in batch_reports:
        if not isinstance(candidate, dict) or candidate.get('complete') is not True:
            return None
        results = candidate.get('results')
        if not isinstance(results, list) or not results:
            return None
        members = []
        for result in results:
            if not isinstance(result, dict):
                return None
            source_message = (
                result.get('source_message_id') or result.get('message_id') or candidate.get('source_message_id')
            )
            item = by_key.get((source_message, result.get('output_id')))
            if item is None and result.get('result_id'):
                item = next((item for item in prepared if item[1].result_id == result['result_id']), None)
            if (
                item is None
                or item[1].batch_id != candidate.get('batch_id')
                or item[1].message_id != candidate.get('source_message_id')
            ):
                return None
            members.append(item)
        fresh = [item for item in members if item[1].id in newly_prepared]
        if not fresh:
            continue
        member_ids = {item[1].id for item in members}
        batch_ids = {
            raw.id
            for _, raw, _ in prepared
            if raw.batch_id == candidate.get('batch_id') and raw.message_id == candidate.get('source_message_id')
        }
        if len(member_ids) != len(members) or member_ids != batch_ids:
            return None
        # Never publish losing candidate accounting for an already
        # prepared member in a partially overlapping admission.
        reported_sources.update(item[1].id for item in fresh)
        report = copy.deepcopy(candidate)
        previous = _previous_results(selections, (item for item in members if item[1].id not in newly_prepared))
        canonical_results = []
        for result, (row, raw, context) in zip(results, members):
            resolved = resolved_selection(row, raw, context)
            if row.context_id is not None and context is None:
                # Shared history replays raw text without the private projection's operation.
                result = {}
                report['complete'] = False
            elif raw.id not in newly_prepared:
                result = previous.get(row.id, {})
                if not result:
                    # A legacy selection may have no recoverable operation. Keep
                    # its proven counts without attributing a later decision to it.
                    report['complete'] = False
            canonical_results.append(
                {
                    **result,
                    'selection_id': row.id,
                    'context_id': resolved['context_id'],
                    'message_id': raw.message_id,
                    'source_message_id': raw.message_id,
                    'output_id': raw.output_id,
                    'result_id': raw.result_id,
                    'method': resolved['method'],
                    'allocated_tokens': resolved['allocation'],
                    'original_tokens': resolved['original_tokens'],
                    'processed_tokens': resolved['processed_tokens'],
                }
            )
        report['results'] = canonical_results
        report['original_tokens'] = sum(item['original_tokens'] for item in canonical_results)
        report['processed_tokens'] = sum(item['processed_tokens'] for item in canonical_results)
        report['recorded_at'] = max(item[0].recorded_at for item in fresh)
        report['decision_id'] = str(candidate.get('decision_id') or fresh[0][0].decision_id)
        envelope = {
            'model': model_id,
            'branch_id': branch_id,
            'recorded_at': report['recorded_at'],
            'last_tool_batch': report,
            'source_refs': [
                _report_ref(row, raw, result['context_id']) for (row, raw, _), result in zip(members, canonical_results)
            ],
        }
        for position, (row, _, _) in enumerate(fresh):
            # One row holds the report for its whole admission. Readers need a single copy.
            row.batch_report = None if position else envelope
            row.recorded_at = report['recorded_at']
            row.decision_id = report['decision_id']
    if not required_reports <= reported_sources:
        return None
    if validate is not None:
        fresh_ids = {row.id for key, (row, _, _) in newly_prepared.items() if key in required_reports}
        # Pure payload accounting only: never make provider/tool
        # requests while holding the source transaction.
        if not validate([resolved_selection(*item) for item in prepared], fresh_ids):
            return None
    return {
        'canonical': [resolved_selection(*item) for item in selected],
        'writes': [
            record_dict(row) for row, _, _ in newly_prepared.values() if original_rows.get(row.id) != record_dict(row)
        ],
    }


def resolve_selections(snapshot, chat_id, model_id, branch_id, selections, contexts):
    """Read replay text and its accounting from the same validated branch."""
    branch = _BranchSources(snapshot, branch_id)
    effective = effective_selections(snapshot, chat_id, model_id, branch_id, selections, contexts, branch=branch)
    return (
        [resolved_selection(*item) for item in effective.values()],
        latest_valid_accounting(snapshot, effective, chat_id, model_id, branch_id, branch=branch),
    )


def latest_valid_accounting(snapshot, effective, chat_id, model_id, branch_id, *, branch=None):
    branch = branch or _BranchSources(snapshot, branch_id)
    reports = [
        item[0].batch_report
        for item in effective.values()
        if item[0].state == 'prepared'
        and item[0].batch_report
        and not (item[0].context_id is not None and item[2] is None)
    ]
    reports.sort(
        key=lambda report: (
            report.get('recorded_at', 0),
            report.get('last_tool_batch', {}).get('decision_id', ''),
        ),
        reverse=True,
    )
    for report in reports:
        if report.get('model') != model_id or report.get('branch_id') not in branch.ranks:
            continue
        batch = report.get('last_tool_batch') or {}
        refs = report.get('source_refs') or []
        if type(batch.get('complete')) is not bool or not refs or len(refs) != len(batch.get('results') or []):
            continue
        valid = True
        for ref in refs:
            raw = stored_source(branch, SimpleNamespace(**ref, chat_id=chat_id))
            if (
                raw is None
                or raw.message_id != batch.get('source_message_id')
                or raw.batch_id != batch.get('batch_id')
                or raw.id not in effective
                or effective[raw.id][0].state != 'prepared'
                or effective[raw.id][0].id != ref.get('selection_id')
                or resolved_selection(*effective[raw.id])['context_id'] != ref.get('context_id')
            ):
                valid = False
                break
        if valid:
            resolved = copy.deepcopy(report)
            # A later admission on an ancestor may add another member
            # without changing this branch's winning projection. Keep
            # the historic decision, explicitly marked as partial.
            current_ids = {
                row.id
                for row, raw, _ in effective.values()
                if row.state == 'prepared'
                and raw.message_id == batch.get('source_message_id')
                and raw.batch_id == batch.get('batch_id')
            }
            resolved['last_tool_batch']['complete'] = batch['complete'] and current_ids == {
                ref['selection_id'] for ref in refs
            }
            return resolved
    return None
