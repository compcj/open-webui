"""Deterministic reductions of one request, used only when nothing better is left.

The result is never stored. Raw history stays complete, and the next compaction
summarizes it again from the original messages.
"""

from __future__ import annotations

import json
import re

from open_webui.utils import context_compaction_v2 as v2

NOTICE = (
    'The older messages could not be summarized. These are incomplete excerpts of them, oldest first. '
    'Read a source again instead of guessing what is missing.'
)
# Most useful first: what the user asked, what was answered, then what the tools returned.
LIMITS = (('user', 600), ('assistant', 300), ('tool', 120))


_FRAME_TAG = re.compile(f'<(?=/?{v2.HISTORY_START.strip("<>")})')


def _quoted(text) -> str:
    """One line of data. It cannot imitate another entry or close the history frame."""
    return _FRAME_TAG.sub(r'\\u003c', json.dumps(str(text), ensure_ascii=False)[1:-1])


def _entries(messages: list[dict]) -> list[tuple[str, str, str]]:
    entries = []
    for message in messages:
        role = message.get('role')
        text = _quoted(v2.text_content(message).strip())
        if role == 'tool':
            entries.append(('tool', 'Tool result', text))
            continue
        if text:
            entries.append(('user', 'User', text) if role == 'user' else ('assistant', 'Assistant', text))
        for call in message.get('tool_calls') or []:
            function = v2.as_dict(call.get('function'))
            entries.append(('tool', f'Tool call {function.get("name", "")}', _quoted(function.get('arguments') or '')))
    return entries


def history_excerpt(previous: str, messages: list[dict], budget: int) -> str:
    """Fit the previous handoff and the newest entries of each kind inside ``budget`` tokens."""
    from open_webui.utils.tool_result_budget import _prefix, both_ends

    parts = [NOTICE]
    remaining = budget - v2.estimate_text(NOTICE) - 32
    if previous and remaining > 0:
        # Older facts exist only here.
        previous = _prefix(previous, remaining * 2 // 3 if messages else remaining)
        parts.append(f'Earlier summary:\n{previous}')
        remaining -= v2.estimate_text(parts[-1]) + 2
    entries, kept = _entries(messages), {}
    for kind, limit in LIMITS:
        for index in range(len(entries) - 1, -1, -1):
            if entries[index][0] != kind:
                continue
            if remaining < 64:
                break
            _, label, text = entries[index]
            line = f'{label}: {both_ends(text, min(limit, remaining - 16), " [...] ")}'
            cost = v2.estimate_text(line) + 2
            if cost > remaining:
                break
            kept[index] = line
            remaining -= cost
    omitted = len(entries) - len(kept)
    if omitted:
        parts.append(f'({omitted} older entries are omitted)')
    parts.extend(kept[index] for index in sorted(kept))
    return '\n'.join(parts)


def fit_history_excerpt(original, sources, previous, plan: v2._HistoryPlan, limits: v2._HistoryLimits, tool_plan):
    """Fit only this send, preserving the original checkpoint and every raw message."""
    budget = limits.budget
    messages = original['messages']
    measure = tool_plan.reserve if tool_plan else v2.estimate_payload_tokens
    goal = budget.threshold
    passes = [(plan.initial, goal), (plan.initial, limits.sendable)]
    if limits.rejected_size:
        goal = min(goal, limits.aim - limits.reserve)
        proven = min(goal, max(limits.accepted, limits.rejected_size // 4) - limits.reserve)
        passes = [(plan.initial, proven), (plan.optional, proven), (plan.initial, goal), (plan.optional, goal)]
    # What a refusal taught never rejects locally: the smallest request within B is still sent.
    room = budget.input_budget
    passes += [(plan.optional, limits.sendable), (plan.optional, room), (plan.optional, room + plan.tool_spare)]
    for selected, ceiling in passes:
        covered = selected | plan.handoffs
        if not covered:
            continue
        body = {**original, 'messages': v2.place_history(messages, covered, v2.history_message(''))}
        space = min(max(2 * limits.summary_reserve, 1024), ceiling - measure(body))
        if space < 128:
            continue
        text = history_excerpt(previous, [sources[i] for i in sorted(selected)], space)
        body['messages'] = v2.place_history(messages, covered, v2.history_message(text))
        size = measure(body)
        if size <= ceiling and size < limits.reserved_tokens:
            return body, size
    return None


IMAGE_NOTE = '[A tool image is left out of this request because it does not fit. The original is saved in the chat.]'


def _without_images(message: dict, count: int) -> dict:
    """Replace the first ``count`` images of a tool result with a note."""
    result = {**message, '_context_original_key': message.get('_context_original_key') or v2.message_key(message)}
    if message.get('role') == 'user':
        result['_tool_image_context'] = True  # Without images it is still part of the tool group.
    if message.get('images'):  # Ollama
        count = min(count, len(message['images']))
        result['images'] = message['images'][count:]
        result['content'] = '\n'.join([message.get('content') or '', *[IMAGE_NOTE] * count])
        return result
    text_type = 'input_text' if message.get('role') == 'tool' else 'text'
    result['content'] = parts = list(message['content'])
    for index, part in enumerate(parts):
        if count and v2.as_dict(part).get('type') in {'image_url', 'input_image'}:
            parts[index] = {'type': text_type, 'text': f'\n{IMAGE_NOTE}'}
            count -= 1
    return result


def _is_tool_image(message: dict, reply_ids: set) -> bool:
    if not v2.images_in(message):
        return False
    # Chat Completions carries tool images in a user message, which names the reply that called the tool.
    return message.get('role') == 'tool' or (
        message.get('role') == 'user' and message.get('_context_message_id') in reply_ids - {None}
    )


def fit_tool_images(
    payload: dict, required: set, reply_ids: set, plan, ceiling: int, older: int = 0, *, failed_fit=False
) -> dict:
    """Keep as many recent tool images as possible, counting each complete candidate.

    Empty pending text is only a lower bound. If an actual tool reference cannot
    fit, the caller tries again with one fewer image before adopting any selection.
    """
    messages = payload.get('messages') or []
    groups = [
        range(g.start, g.end) for g in v2.atomic_groups(messages) if not required.isdisjoint(range(g.start, g.end))
    ]
    images = [
        (index, v2.images_in(messages[index]))
        for group in groups
        if any(messages[i].get('role') == 'tool' for i in group)
        for index in group
        if _is_tool_image(messages[index], reply_ids)
    ]
    if not images:
        return payload
    indices = [index for group in groups for index in group]
    if len(indices) < len(messages):
        ceiling -= older

    def candidate(count):
        if not count:
            return payload
        result = {**payload, 'messages': list(messages)}
        for index, available in images:
            result['messages'][index] = _without_images(messages[index], min(count, available))
            count -= available
            if count <= 0:
                break
        return result

    def fits(body):
        kept = {**body, 'messages': [body['messages'][index] for index in indices]}
        if plan:
            kept = plan.without_pending_text(kept)
        return v2.estimate_payload_tokens(kept) <= ceiling

    if not failed_fit and fits(payload):
        return payload
    low, high = 1, sum(count for _, count in images)
    best = payload
    while low <= high:
        middle = (low + high) // 2
        trial = candidate(middle)
        if fits(trial):
            best, high = trial, middle - 1
        else:
            low = middle + 1
    return best
