from __future__ import annotations

import copy
from itertools import takewhile
import logging
import re
from typing import Any

from fastapi.responses import JSONResponse
from open_webui.models.chats import Chats
from open_webui.models.config import Config
from open_webui.utils.chat_id import is_saved_chat_id
from open_webui.utils.context_compaction_config import load_compaction_settings
from open_webui.utils.context_compaction_v2 import resolve_context_window
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import (
    convert_output_to_messages,
    get_content_from_message,
    get_last_user_message,
    get_message_list,
    get_system_message,
    is_empty_reply,
)
from open_webui.utils.payload import apply_params_to_form_data
from open_webui.utils.task import (
    prompt_template,
    prompt_variables_template,
    replace_messages_variable,
    replace_prompt_variable,
)

log = logging.getLogger(__name__)

BASE64_DATA_URI_RE = re.compile(r'data:[\w/+.;=%-]*;base64,[A-Za-z0-9+/=]*')
# Not counted: our own bookkeeping, plus reasoning ciphertext whose length says nothing about its tokens.
OUTPUT_METADATA_KEYS = {
    'encrypted_content',
    'id',
    'original_arguments',
    'display_labels',
    'tool_id',
    'tool_type',
    'started_at',
    'ended_at',
    'duration',
}

DEFAULT_CONTEXT_COMPACTION_PROMPT = """### Task:
Summarize the conversation history that will be compacted out of the active chat context.

### Instructions:
- Preserve key decisions, user preferences, and constraints.
- Preserve files, artifacts, tool results, and code changes that matter going forward.
- Preserve the current task state, unresolved questions, and next steps.
- Be factual and specific. Do not invent details.
- Keep the summary concise, but complete enough for the assistant to continue without the removed messages.

### Previous Summary:
{{PREVIOUS_SUMMARY}}

### Messages Being Compacted:
{{COMPACTED_MESSAGES}}

### Recent Messages Kept In Context:
{{RECENT_MESSAGES}}"""


async def compact_messages_for_request(
    request,
    user,
    messages: list[dict],
    metadata: dict,
    model_id: str,
    models: dict,
    system_prompt: str = '',
    *,
    form_data: dict | None = None,
    bypass_system_prompt: bool = False,
) -> tuple[list[dict], str | None, list[dict] | bool]:
    config = await _load_config()
    state = getattr(request.state, 'context_compaction', None)
    if state is not None:
        config['enable'] = state.get('mode') == 'legacy'
    if not config['enable']:
        return messages, None, False

    system_messages = [messages[0]] if messages and messages[0].get('role') == 'system' else []
    messages = messages[1:] if system_messages else messages

    messages, previous_summary = _apply_latest_summary_checkpoint(messages)
    system_prompt = system_prompt or (get_content_from_message(system_messages[0]) if system_messages else '')
    token_threshold = _resolve_token_threshold(config['token_threshold'], config['token_cap'], metadata)
    settings = (state or {}).get('settings') or await load_compaction_settings()
    context_window = await resolve_context_window(
        model_id, models, settings.default_context_window, metadata.get('params') or {}
    )
    token_threshold = min(token_threshold, context_window)
    if not _exceeds_token_threshold(messages, system_prompt, previous_summary, token_threshold):
        return [*system_messages, *messages], previous_summary, False

    boundary = _find_compaction_boundary(messages, config['retention_percentage'])
    compacted_messages = messages[:boundary]
    recent_messages = messages[boundary:]
    if not compacted_messages or not recent_messages:
        return [*system_messages, *messages], previous_summary, False

    before_tokens = (
        _estimate_tokens(system_prompt) + _estimate_tokens(previous_summary or '') + _estimate_messages_tokens(messages)
    )
    event_context = {
        **_build_context_usage(before_tokens, token_threshold),
        'mode': 'legacy',
        'model': model_id,
        'context_window': context_window,
        'effective_context_window': context_window,
        'input_budget': context_window,
        'remaining_tokens': max(0, token_threshold - before_tokens),
        'before_tokens': before_tokens,
    }
    event_emitter = None
    if metadata.get('chat_id') and metadata.get('message_id'):
        from open_webui.socket.main import get_event_emitter

        event_emitter = await get_event_emitter(metadata)

    if event_emitter:
        await event_emitter(
            {
                'type': 'context_compaction',
                'data': {
                    **event_context,
                    'action': 'context_compaction',
                    'description': 'Compacting context',
                    'done': False,
                },
            }
        )

    try:
        summary = await _generate_summary(
            request,
            form_data,
            user,
            model_id,
            models,
            compacted_messages,
            recent_messages,
            previous_summary,
            config['prompt_template'],
            bypass_system_prompt,
        )
    except Exception:
        if event_emitter:
            await event_emitter(
                {
                    'type': 'context_compaction',
                    'data': {
                        **event_context,
                        'action': 'context_compaction',
                        'description': 'Context compaction failed',
                        'done': True,
                        'error': True,
                    },
                }
            )
        raise

    chat_id = metadata.get('chat_id')
    checkpoint_message_id = (
        recent_messages[0].get('id') or metadata.get('user_message_id') or metadata.get('message_id')
    )
    # Only whole-turn user boundaries correspond to persisted chat checkpoints.
    if recent_messages[0].get('role') == 'user' and is_saved_chat_id(chat_id) and checkpoint_message_id:
        await Chats.upsert_message_to_chat_by_id_and_message_id(
            chat_id,
            checkpoint_message_id,
            {'contextSummary': summary},
            touch=False,
        )

    log.info(
        'Compacted chat context for chat=%s checkpoint=%s response=%s dropped=%d kept=%d summary_chars=%d',
        chat_id,
        checkpoint_message_id,
        metadata.get('message_id'),
        len(compacted_messages),
        len(recent_messages),
        len(summary),
    )

    if event_emitter:
        await event_emitter(
            {
                'type': 'context_compaction',
                'data': {
                    **event_context,
                    'action': 'context_compaction',
                    **_build_context_usage(
                        _estimate_tokens(system_prompt)
                        + _estimate_tokens(summary)
                        + _estimate_messages_tokens(recent_messages),
                        token_threshold,
                    ),
                    'after_tokens': _estimate_tokens(system_prompt)
                    + _estimate_tokens(summary)
                    + _estimate_messages_tokens(recent_messages),
                    'remaining_tokens': max(
                        0,
                        token_threshold
                        - _estimate_tokens(system_prompt)
                        - _estimate_tokens(summary)
                        - _estimate_messages_tokens(recent_messages),
                    ),
                    'description': 'Context compacted',
                    'done': True,
                    'checkpoint_message_id': (
                        recent_messages[0].get('id') if recent_messages[0].get('role') == 'user' else None
                    ),
                    'context_summary': summary,
                },
            }
        )

    return [*system_messages, *recent_messages], summary, compacted_messages


async def apply_summary_checkpoint(messages: list[dict], *, request=None) -> tuple[list[dict], str | None]:
    state = getattr(getattr(request, 'state', None), 'context_compaction', None)
    enabled = state.get('mode') == 'legacy' if state is not None else (await _load_config())['enable']
    if not enabled:
        return messages, None

    system_messages = [messages[0]] if messages and messages[0].get('role') == 'system' else []
    messages = messages[1:] if system_messages else messages

    messages, summary = _apply_latest_summary_checkpoint(messages)
    return [*system_messages, *messages], summary


async def compact_chat_branch(request, user, chat: Any, model_id: str, models: dict) -> dict:
    settings = await load_compaction_settings()
    if settings.mode == 'off':
        return {'ok': True, 'compacted': False, 'reason': 'disabled', 'mode': 'off'}
    if settings.mode == 'v2':
        if (models.get(model_id) or {}).get('pipe'):
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail='V2 compaction does not manage third-party Pipe context.')
        from open_webui.utils.context_compaction_v2 import compact_v2_chat_branch

        return await compact_v2_chat_branch(request, user, chat, model_id, models)
    result = await _compact_legacy_chat_branch(request, user, chat, model_id, models)
    return {**result, 'mode': 'legacy'}


async def _compact_legacy_chat_branch(request, user, chat: Any, model_id: str, models: dict) -> dict:
    config = await _load_config()
    if not config['enable']:
        return {'ok': True, 'compacted': False, 'reason': 'disabled'}

    chat_data = chat.chat or {}
    history = chat_data.get('history') or {}
    current_id = getattr(chat, 'current_message_id', None) or history.get('currentId')
    if not current_id:
        current_id = chat_data.get('currentId') or chat_data.get('branchPointMessageId')
    if not current_id and isinstance(chat_data.get('messages'), list) and chat_data['messages']:
        current_id = chat_data['messages'][-1].get('id')
    if not current_id:
        return {'ok': True, 'compacted': False, 'reason': 'empty'}

    messages_map = await Chats.get_messages_map_by_chat_id(chat.id)
    if not messages_map:
        messages_map = history.get('messages') or {}

    seen = set()
    while current_id and is_empty_reply(messages_map.get(current_id) or {}):
        if current_id in seen:
            return {'ok': True, 'compacted': False, 'reason': 'empty'}
        seen.add(current_id)
        current_id = messages_map[current_id].get('parentId')
    if not current_id:
        return {'ok': True, 'compacted': False, 'reason': 'empty'}

    messages, previous_summary = _apply_latest_summary_checkpoint(get_message_list(messages_map, current_id))
    compacted_messages = messages[:-1]
    recent_messages = messages[-1:]
    if not compacted_messages or not recent_messages:
        return {'ok': True, 'compacted': False, 'reason': 'too_short'}

    summary = await _generate_summary(
        request,
        None,
        user,
        model_id,
        models,
        compacted_messages,
        recent_messages,
        previous_summary,
        config['prompt_template'],
    )
    await Chats.upsert_message_to_chat_by_id_and_message_id(
        chat.id, current_id, {'contextSummary': summary}, touch=False
    )

    return {
        'ok': True,
        'compacted': True,
        'dropped_messages': len(compacted_messages),
        'kept_messages': len(recent_messages),
        'summary_chars': len(summary),
    }


async def _load_config() -> dict:
    values = await Config.get_many(
        'chat.context_compaction.enable',
        'chat.context_compaction.mode',
        'chat.context_compaction.token_threshold',
        'chat.context_compaction.token_cap',
        'chat.context_compaction.retention_percentage',
        'chat.context_compaction.prompt_template',
    )
    token_threshold = _parse_positive_int(values.get('chat.context_compaction.token_threshold')) or 80000
    return {
        'enable': (
            values.get('chat.context_compaction.mode')
            or ('legacy' if values.get('chat.context_compaction.enable') else 'off')
        )
        == 'legacy',
        'token_threshold': token_threshold,
        'token_cap': _parse_positive_int(values.get('chat.context_compaction.token_cap')) or token_threshold,
        'retention_percentage': _clamp_retention_percentage(values.get('chat.context_compaction.retention_percentage')),
        'prompt_template': values.get('chat.context_compaction.prompt_template', '') or '',
    }


def _parse_positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _clamp_retention_percentage(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 40
    return min(50, max(10, parsed))


def _resolve_token_threshold(global_threshold: int, global_cap: int, metadata: dict) -> int:
    configured_threshold = _parse_positive_int((metadata.get('params') or {}).get('compact_token_threshold'))
    return min(configured_threshold or global_threshold, global_cap)


def _usage_token_count(usage: dict) -> int:
    prompt_tokens = int(usage.get('prompt_tokens') or usage.get('prompt_eval_count') or 0)
    if not prompt_tokens and (usage.get('prompt_n') is not None or usage.get('cache_n') is not None):
        prompt_tokens = int(usage.get('prompt_n') or 0) + int(usage.get('cache_n') or 0)
    if not prompt_tokens:
        prompt_tokens = int(usage.get('input_tokens') or 0)

    completion_tokens = int(
        usage.get('completion_tokens')
        or usage.get('output_tokens')
        or usage.get('eval_count')
        or usage.get('predicted_n')
        or 0
    )
    return prompt_tokens + completion_tokens


async def get_chat_context_usage(
    chat: Any, model_id: str | None = None, models: dict | None = None, *, current_id: str | None = None
) -> dict | None:
    settings = await load_compaction_settings()
    if settings.mode == 'off':
        return None
    models = models or {}
    if not model_id:
        chat_models = (chat.chat or {}).get('models') or []
        model_id = chat_models[0] if chat_models else None
    if settings.mode == 'v2':
        from open_webui.utils.context_compaction_v2 import get_v2_chat_context_usage

        return await get_v2_chat_context_usage(chat, model_id, models, current_id=current_id)
    result = await _get_legacy_chat_context_usage(chat, model_id, models, current_id=current_id)
    if result:
        result.update(mode='legacy', model=model_id, remaining_tokens=max(0, result['threshold'] - result['tokens']))
    return result


async def _get_legacy_chat_context_usage(
    chat: Any, model_id: str | None = None, models: dict | None = None, *, current_id: str | None = None
) -> dict | None:
    chat_data = chat.chat or {}
    history = chat_data.get('history') or {}
    current_id = current_id or getattr(chat, 'current_message_id', None) or history.get('currentId')
    if not current_id:
        current_id = chat_data.get('currentId') or chat_data.get('branchPointMessageId')
    if not current_id and isinstance(chat_data.get('messages'), list) and chat_data['messages']:
        current_id = chat_data['messages'][-1].get('id')

    config = await _load_config()
    # A chat created for an upload has no messages yet; its threshold is still needed.
    messages_map = await Chats.get_messages_map_by_chat_id(chat.id)
    messages = get_message_list(messages_map or history.get('messages') or {}, current_id)

    params = ((chat.chat or {}).get('params') or {}).copy()
    if model_id:
        params['model'] = model_id
    threshold = _resolve_token_threshold(config['token_threshold'], config['token_cap'], {'params': params})
    settings = await load_compaction_settings()
    context_window = settings.default_context_window
    if model_id:
        context_window = await resolve_context_window(model_id, models or {}, settings.default_context_window, params)
    threshold = min(threshold, context_window)

    def usage_result(tokens):
        return {
            **_build_context_usage(tokens, threshold),
            'branch_id': current_id,
            'mode': 'legacy',
            'model': model_id,
            'context_window': context_window,
            'effective_context_window': context_window,
            'input_budget': context_window,
            'remaining_tokens': max(0, threshold - tokens),
        }

    messages, previous_summary = _apply_latest_summary_checkpoint(messages)

    return usage_result(_estimate_request_tokens(messages, '', previous_summary))


def _build_context_usage(tokens: int, threshold: int) -> dict:
    return {
        'tokens': tokens,
        'estimated_tokens': tokens,
        'threshold': threshold,
        'percent': round((tokens / threshold) * 100) if threshold > 0 else 0,
        'source': 'estimated',
    }


def estimate_context_breakdown(form_data: dict, summary: str | None, model_system: str | None = None) -> dict:
    """Estimated tokens of the request parts that are not conversation.

    model_system is the model's own system prompt, which provider routes add after this runs.
    """
    system_message = get_system_message(form_data.get('messages', []))
    system_tokens = _estimate_tokens(get_content_from_message(system_message) or '') if system_message else 0
    # The summary rides in the system message as its last block.
    summary_tokens = _estimate_tokens(f'[CONVERSATION SUMMARY]\n{summary}') if summary else 0
    return {
        'system': max(0, system_tokens - summary_tokens) + _estimate_tokens(model_system or ''),
        'summary': summary_tokens,
        'tools': _estimate_tokens(form_data.get('tools')),
    }


def _get_context_summary_from_message(message: dict) -> str | None:
    value = message.get('contextSummary') or message.get('context_summary')
    return value if isinstance(value, str) and value.strip() else None


def _apply_latest_summary_checkpoint(messages: list[dict]) -> tuple[list[dict], str | None]:
    for idx in range(len(messages) - 1, -1, -1):
        message = messages[idx]
        value = message.get('contextSummary') or message.get('context_summary')
        if isinstance(value, str) and value.strip():
            # Rerun without the summary so a tool-loop reply keeps its mid-turn trim.
            if message.get('output'):
                [trimmed_message], _ = _apply_latest_summary_checkpoint(
                    [{**message, 'contextSummary': None, 'context_summary': None}]
                )
                message = {**message, 'output': trimmed_message['output']}
            # A reply compacted on demand, and replies counted before the summary, carry the replaced history's usage.
            messages = [message, *messages[idx + 1 :]]
            idx = next(
                (
                    position
                    for position, earlier_message in enumerate(messages)
                    if earlier_message.get('id') == message.get('contextSummaryReplyId')
                ),
                0,
            )
            return [
                {key: item for key, item in earlier_message.items() if key != 'usage'}
                for earlier_message in messages[: idx + 1]
            ] + messages[idx + 1 :], value

        marker = next(
            (
                item
                for item in reversed(message.get('output') or [])
                if isinstance(item, dict)
                and item.get('type') == 'open_webui:context_compaction'
                and isinstance(item.get('call_id'), str)
                and item['call_id']
                and isinstance(item.get('summary'), str)
                and item['summary'].strip()
            ),
            None,
        )
        if not marker:
            continue

        # A tool-loop checkpoint can retain output from an earlier reply.
        for cut_idx in range(idx, -1, -1):
            output = messages[cut_idx].get('output') or []
            start = next(
                (
                    position
                    for position, item in enumerate(output)
                    if item.get('type') == 'function_call' and item.get('call_id') == marker['call_id']
                ),
                None,
            )
            if start is None:
                summary = messages[cut_idx].get('contextSummary') or messages[cut_idx].get('context_summary')
                if cut_idx < idx and isinstance(summary, str) and summary.strip():
                    break
            else:
                while start and output[start - 1].get('type') != 'function_call_output':
                    start -= 1
                # No model call answered after the compaction, so this usage predates it.
                if message['output'][-1] is marker:
                    messages = [
                        {key: value for key, value in earlier_message.items() if key != 'usage'}
                        for earlier_message in messages[: idx + 1]
                    ] + messages[idx + 1 :]
                return [
                    *messages[max(0, cut_idx - 1) : cut_idx],
                    {
                        **messages[cut_idx],
                        'output': [
                            item for item in output[start:] if item.get('type') != 'open_webui:context_compaction'
                        ],
                    },
                    *messages[cut_idx + 1 :],
                ], marker['summary']

    return messages, None


def _estimate_request_tokens(messages: list[dict], system_prompt: str, summary: str | None) -> int:
    for idx in range(len(messages) - 1, -1, -1):
        message = messages[idx]
        usage = message.get('usage') or (message.get('info') or {}).get('usage')
        if isinstance(usage, dict) and (tokens := _usage_token_count(usage)):
            for item in reversed(message.get('output') or []):
                if not isinstance(item, dict) or item.get('type') != 'function_call_output':
                    break
                tokens += _estimate_tokens(item)
            return tokens + _estimate_messages_tokens(messages[idx + 1 :])
    return _estimate_tokens(system_prompt) + _estimate_tokens(summary or '') + _estimate_messages_tokens(messages)


def _exceeds_token_threshold(messages: list[dict], system_prompt: str, summary: str | None, threshold: int) -> bool:
    return threshold > 0 and _estimate_request_tokens(messages, system_prompt, summary) > threshold


def _reported_tokens(message: dict) -> int:
    """Tokens the provider reported for this reply, or 0 when it reported none."""
    usage = message.get('usage') or (message.get('info') or {}).get('usage')
    if not isinstance(usage, dict) or not (tokens := _usage_token_count(usage)):
        return 0
    # Tool results that end the reply came back after the report, e.g. ones too long for the model to answer.
    outputs = takewhile(lambda item: item.get('type') == 'function_call_output', reversed(message.get('output') or []))
    return tokens + _estimate_output_tokens(list(outputs))


def _find_compaction_boundary(messages: list[dict], retention_percentage: int = 40) -> int:
    retention_percentage = _clamp_retention_percentage(retention_percentage)
    keep_count = max(2, len(messages) * retention_percentage // 100)
    target = max(1, len(messages) - keep_count)
    if any(message.get('role') == 'tool' for message in messages):
        # Keep each call/result batch and its following image messages together.
        boundaries = [
            idx
            for idx, message in enumerate(messages)
            if message.get('role') == 'assistant' and message.get('tool_calls')
        ][1:]
    else:
        boundaries = [idx for idx, message in enumerate(messages) if message.get('role') == 'user'][1:]
        # The first later user turn stays a valid boundary even inside the retained share.
        target = max(target, min(boundaries, default=0))
    return next((idx for idx in reversed(boundaries) if idx <= target), 0)


async def _generate_summary(
    request,
    form_data: dict | None,
    user,
    model_id: str,
    models: dict,
    compacted_messages: list[dict],
    recent_messages: list[dict],
    previous_summary: str | None,
    summary_prompt_template: str,
    bypass_system_prompt: bool = False,
) -> str:
    from open_webui.utils.chat import generate_chat_completion

    if getattr(request.state, 'direct', False) and hasattr(request.state, 'model'):
        models = {**dict(models.items()), request.state.model['id']: request.state.model}

    task_config = await Config.get_many(
        'system_model.params',
        'chat.context_compaction.model',
    )
    context_compaction_model = task_config.get('chat.context_compaction.model')
    compaction_model_id = context_compaction_model if context_compaction_model in models else model_id
    if compaction_model_id not in models:
        raise ValueError('No available model for context compaction')

    summary_prompt_template = summary_prompt_template.strip() or DEFAULT_CONTEXT_COMPACTION_PROMPT
    recent_message_prefix = _message_prefix(recent_messages[0])
    has_unique_prefix = (
        recent_message_prefix
        and sum(
            _message_prefix(message) == recent_message_prefix for message in [*compacted_messages, *recent_messages]
        )
        == 1
    )
    # The text-only prompt formatter otherwise omits tool names and arguments.
    compacted_messages, recent_messages = list(compacted_messages), list(recent_messages)
    for messages in (compacted_messages, recent_messages):
        for idx, message in enumerate(messages):
            if message.get('tool_calls'):
                messages[idx] = {
                    **message,
                    'content': f'{get_content_from_message(message) or ""}\n[TOOL CALLS] {JSONCodec.dumps(message["tool_calls"])}',
                }

    async def render_prompt(template: str) -> str:
        all_messages = [*compacted_messages, *recent_messages]
        prompt = replace_prompt_variable(template, get_last_user_message(all_messages) or '')
        prompt = replace_messages_variable(prompt, all_messages)
        prompt = replace_messages_variable(prompt, compacted_messages, 'COMPACTED_MESSAGES')
        prompt = replace_messages_variable(prompt, recent_messages, 'RECENT_MESSAGES')
        prompt = prompt_variables_template(prompt, {'{{PREVIOUS_SUMMARY}}': previous_summary or ''})
        return await prompt_template(prompt, user)

    system_model_params = task_config.get('system_model.params') or {}
    if not isinstance(system_model_params, dict):
        system_model_params = {}
    system_model_params = {
        key: value for key, value in system_model_params.items() if value is not None and value != ''
    }

    metadata = {
        **(request.state.metadata if hasattr(request.state, 'metadata') else {}),
        'task': 'context_compaction',
    }

    # Replaying the chat request unchanged lets the provider read the history from its prompt cache.
    # A repeated or transformed boundary cannot safely identify the history to discard.
    if (
        form_data
        and compaction_model_id == model_id
        and has_unique_prefix
        and sum(_message_prefix(message) == recent_message_prefix for message in form_data['messages']) == 1
    ):
        prompt = await render_prompt(
            prompt_variables_template(
                summary_prompt_template,
                {
                    '{{COMPACTED_MESSAGES}}': (
                        'Every non-system message above before (excluding) the message beginning with '
                        f'"{recent_message_prefix}".'
                    ),
                    '{{RECENT_MESSAGES}}': (
                        f'The message above beginning with "{recent_message_prefix}" and every message after it.'
                    ),
                },
            )
        )
        payload = {
            'model': compaction_model_id,
            'messages': [*copy.deepcopy(form_data['messages']), {'role': 'user', 'content': prompt}],
            'stream': False,
            'metadata': metadata,
        }
        if form_data.get('tools'):
            payload['tools'] = copy.deepcopy(form_data['tools'])
        try:
            response = await generate_chat_completion(
                request,
                form_data=apply_params_to_form_data(payload, models[compaction_model_id], system_model_params),
                user=user,
                bypass_system_prompt=bypass_system_prompt,
            )
        except Exception:
            response = None
        summary = _response_text(response).strip()
        if summary:
            return summary

    prompt = await render_prompt(summary_prompt_template)
    payload = {
        'model': compaction_model_id,
        'messages': [{'role': 'user', 'content': prompt}],
        'stream': False,
        'metadata': metadata,
    }

    payload = apply_params_to_form_data(payload, models[compaction_model_id], system_model_params)
    response = await generate_chat_completion(request, form_data=payload, user=user)
    summary = _response_text(response).strip()
    if summary:
        return summary

    parts = [previous_summary] if previous_summary else []
    for message in compacted_messages:
        content = get_content_from_message(message)
        if content:
            parts.append(f'- {message.get("role", "unknown")}: {content[:500]}')
    return '\n'.join(parts)[:4000]


def _message_prefix(message: dict) -> str:
    content = get_content_from_message(message) or ' '.join(
        f'{tool_call["function"]["name"]}({tool_call["function"]["arguments"]})'
        for tool_call in message.get('tool_calls') or []
    )
    return content.strip()[:200]


def _response_text(response: Any) -> str:
    if isinstance(response, list) and len(response) == 1:
        response = response[0]

    if isinstance(response, JSONResponse):
        try:
            response = JSONCodec.loads(response.body.decode('utf-8', 'replace'))
        except Exception:
            return ''

    if not isinstance(response, dict):
        return ''

    choices = response.get('choices') or []
    if choices:
        message = choices[0].get('message') or {}
        if message.get('tool_calls'):
            return ''
        return message.get('content') or message.get('reasoning_content') or ''

    parts = []
    for item in response.get('output') or []:
        for content in item.get('content') or []:
            if isinstance(content, dict):
                parts.append(content.get('text') or content.get('content') or '')
    return '\n'.join(part for part in parts if part)


def _estimate_messages_tokens(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        total += 4
        content = message.get('content')
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    total += _estimate_tokens(item)
                elif item.get('type') in {'image', 'image_url'}:
                    total += 1000
                else:
                    total += _estimate_tokens(item.get('text') or item.get('content') or item)
        else:
            total += _estimate_tokens(content)

        total += _estimate_output_tokens(message.get('output'))
        total += _estimate_tokens(message.get('tool_calls'))
        files = message.get('files')
        if files:
            # Inline data is not part of the file tags sent to the model.
            total += _estimate_tokens(BASE64_DATA_URI_RE.sub('', JSONCodec.dumps(files, ensure_ascii=False)))
    return total


def _estimate_output_tokens(output: list | None) -> int:
    return _estimate_tokens(
        [
            {key: value for key, value in item.items() if key not in OUTPUT_METADATA_KEYS}
            if isinstance(item, dict)
            else item
            for item in output or []
        ]
        or None
    )


def _estimate_tokens(value: Any) -> int:
    if value is None:
        return 0

    if not isinstance(value, str):
        try:
            value = JSONCodec.dumps(value, ensure_ascii=False)
        except Exception:
            value = str(value)

    if not value:
        return 0

    return max(1, len(value) // 4)
