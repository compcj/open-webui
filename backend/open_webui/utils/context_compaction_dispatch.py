"""Trusted final-send hooks and a bounded context-limit recovery.

Recovery retries only the provider send: middleware/tool execution is never run
again. Stream preludes are held until the first visible delta, allowing an early
provider context error to be recovered without duplicate response content.
"""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from starlette.responses import Response, StreamingResponse


CONTEXT_LIMIT_CODES = {
    'context_length_exceeded',
    'context_window_exceeded',
    'max_context_length_exceeded',
    'exceed_context_size_error',  # llama.cpp
    'model_max_prompt_tokens_exceeded',  # Copilot
    '1261',  # Zhipu / Z.ai
}
# Every phrase names the input or the whole context. Output-token caps are not here.
CONTEXT_LIMIT_TEXT = re.compile(
    '|'.join(
        (
            r'maximum context length',
            r'context length is only \d',  # vLLM
            r'context[ _](?:length|window)[ _]exceeded',
            r'exceeds? the (?:context (?:window|length)|available context size)',
            r'context window exceeds limit',  # MiniMax
            r'exceeds? context limit',  # Anthropic input + max_tokens
            r'context size has been exceeded',  # llama.cpp stream
            r'prompt (?:is )?too long',
            r'prompt exceeds max length|prompt 超长',  # Zhipu / Z.ai
            r'input length exceeds',
            r'input tokens exceed',
            r'input token count.{0,60}(?:exceeds the maximum|only supports up to)',  # Gemini, Vertex
            r'maximum prompt length is \d',  # xAI
            r'exceeded model token limit',  # Moonshot
            r'range of input length should be',  # DashScope
            r'input is too long for requested model',  # Bedrock
            r"longer than the (?:model's context length|maximum model length)",  # SGLang, vLLM
            r'greater than the context length',  # LM Studio
            r'`inputs` tokens \+ `max_new_tokens` must be',  # TGI
            r'prompt token count of \d+ exceeds',
            r'prompt_tokens \(\d+\) must be less than max_seq_len',
        )
    )
)


def _provider_error_fields(error: Any) -> tuple[set[str], list[str]]:
    """Unwrap gateway errors before matching either overflow phrases or token counts.

    A nested JSON response may echo instructions, tools and the rest of the prompt.
    Only error fields can authorize a resend or set a limit.
    """
    codes, messages = set(), []
    has_output = False
    if isinstance(error, Exception):
        if getattr(error, 'status_code', None) == 429:
            return codes, messages
        # Browser-direct RPCs can raise the structured response as the exception argument.
        error = getattr(error, 'detail', None) or (error.args[0] if len(error.args) == 1 else str(error))

    def visit(value, depth=0):
        nonlocal has_output
        if depth >= 8:
            return
        if isinstance(value, bytes):
            value = value.decode('utf-8', errors='replace')
        if isinstance(value, str):
            text = value.strip().removeprefix('data:').strip()
            if text[:1] in {'{', '['}:
                try:
                    value = json.loads(text)
                except (ValueError, RecursionError):
                    return  # Never scan a malformed envelope for echoed text.
            else:
                messages.append(text[:4000].lower())
                return
        if isinstance(value, list):
            for item in value[:8]:
                visit(item, depth + 1)
        if not isinstance(value, dict):
            return
        # A failed non-streaming response can contain completed hosted work too.
        if value.get('item') or value.get('output') or value.get('choices'):
            has_output = True
            return
        for key in ('code', 'type', 'status', 'status_code'):
            if isinstance(value.get(key), (int, str)):
                codes.add(str(value[key]).lower())
        if isinstance(value.get('error'), dict):
            return visit(value['error'], depth + 1)
        if as_dict(value.get('response')).get('error'):
            return visit(value['response'], depth + 1)
        # llama.cpp reports these as individual numeric fields.
        for key in ('n_ctx', 'n_prompt_tokens', 'prompt_tokens'):
            if type(value.get(key)) is int:
                messages.append(f'{key}: {value[key]}')
        # Gateway metadata can include arbitrary request fields. Only raw carries
        # the upstream provider's error envelope.
        raw = as_dict(value.get('metadata')).get('raw')
        if raw:
            visit(raw, depth + 1)
        # Some servers put a short title in error and the explanation in message.
        for key in ('raw', 'response', 'error', 'message', 'detail', 'm'):
            if value.get(key):
                visit(value[key], depth + 1)

    visit(error)
    if has_output or codes & {'rate_limit_exceeded', 'rate_limit_error', '429'}:
        return set(), []
    return codes, messages


@dataclass(frozen=True)
class _Overflow:
    numbers: dict[str, int]


def _overflow(error: Any) -> _Overflow | None:
    """Derive eligibility and counts from a single traversal of the provider response."""
    codes, messages = _provider_error_fields(error)
    if codes & CONTEXT_LIMIT_CODES or any(CONTEXT_LIMIT_TEXT.search(text) for text in messages):
        return _Overflow(_stated_numbers(messages))
    return None


def is_context_limit_error(error: Any) -> bool:
    return _overflow(error) is not None


_N = r'(\d[\d,]{2,11})'
# Providers phrase their own numbers in these ways. Error codes and output caps must not match.
STATED_LIMIT = re.compile(
    '|'.join(
        (
            r'(?:context (?:length|window|size)|model length|token limit|max_seq_len)'
            rf'(?: is| of| only|:|=| )*\(?{_N}',
            rf'(?<!rate )limit is {_N}',
            rf'{_N} maximum context length',  # Mistral
            rf'> ?{_N}(?: maximum|,|\.|$)',  # Anthropic
            rf'must be <=? ?{_N}',  # TGI
            rf'n_ctx: {_N}',  # llama.cpp
        )
    )
)
# These limit the prompt alone. The reply does not count against them.
STATED_PROMPT_LIMIT = re.compile(
    '|'.join(
        (
            rf'maximum prompt length is {_N}',  # xAI
            rf'input tokens exceed the configured limit of {_N}',  # OpenAI
            rf'(?:tokens allowed|only supports up to)[ (:]*{_N}',  # Gemini, Vertex
            rf'prompt token count of [\d,]+ exceeds the limit of {_N}',  # Copilot
            rf'\[1, ?{_N}\]',  # DashScope
        )
    )
)
STATED_INPUT = re.compile(
    '|'.join(
        (
            rf'resulted in {_N} tokens',
            rf'(?:has|contains|passed) {_N} (?:input )?tokens',
            rf'token count (?:is |of )?\(?{_N}',
            rf'(?:too long: |request \(|input \(|prompt_tokens(?::| \()|\(length ) ?{_N}',
            rf'{_N} (?:`inputs` tokens|\+ [\d,]+ >)',
        )
    )
)
# Input and reply limit together. Breakdowns after it can list text and tools separately.
STATED_TOTAL = re.compile(rf'(?:requested(?: about| a total of|:)?|current length is) {_N}(?: |\))(?!output)')
STATED = {'limit': STATED_LIMIT, 'prompt_limit': STATED_PROMPT_LIMIT, 'input': STATED_INPUT, 'total': STATED_TOTAL}


def stated_limit(error: Any) -> dict:
    """The provider's own numbers for a refused request: its limit, and what it counted."""
    _, messages = _provider_error_fields(error)
    return _stated_numbers(messages)


def _stated_numbers(messages: list[str]) -> dict[str, int]:
    found = {}
    for text in messages:
        for name, pattern in STATED.items():
            match = pattern.search(text)
            if match and name not in found:
                found[name] = int(next(group for group in match.groups() if group).replace(',', ''))
    return found


async def apply_context_compaction(request, user, payload: dict, metadata: dict | None, model_id: str) -> dict:
    from open_webui.utils.context_compaction_v2 import SummaryRequestGuard, is_internal_compaction, prepare_v2_request

    state = getattr(request.state, 'context_compaction', None)
    summary_guard = getattr(request.state, 'context_compaction_summary', None)
    if isinstance(summary_guard, SummaryRequestGuard):
        payload = await summary_guard.enforce(payload, model_id)
    elif state and state.get('mode') == 'v2' and not is_internal_compaction():
        # Provider-owned conversation history cannot be measured or compacted locally.
        payload.pop('previous_response_id', None)
        models = request.app.state.MODELS
        if getattr(request.state, 'direct', False) and hasattr(request.state, 'model'):
            models = {**dict(models.items()), request.state.model['id']: request.state.model}
        payload = await prepare_v2_request(
            request, user, payload, metadata or {}, model_id, models, force=bool(state.get('force'))
        )
    from open_webui.utils.context_scope import temporary_request_store

    scoped = temporary_request_store(request)
    if scoped is not None:
        await scoped.history.ensure_active()
    payload.pop('temporary_context', None)
    # Server-only source identity must never become an inference parameter.
    payload['messages'] = [
        {
            key: value
            for key, value in message.items()
            if key
            not in {'_context_message_id', '_context_original_key', '_tool_result_refs', '_tool_image_context', 'usage'}
        }
        for message in payload.get('messages', [])
    ]
    return payload


def as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def response_error(response):
    # A proxy may relay the provider's JSON as text/plain, which arrives as a plain response.
    if isinstance(response, Response) and response.status_code >= 400 and getattr(response, 'body', None) is not None:
        body = bytes(response.body).decode('utf-8', errors='replace')
        try:
            return json.loads(body)
        except ValueError:
            return body
    if isinstance(response, dict) and response.get('error'):
        return response['error']
    return None


# Responses streams repeat the request's instructions and tools here, before any output.
STREAM_PRELUDE = ('response.created', 'response.in_progress', 'response.queued')
PRELUDE_LIMIT = 65536
MAX_RESENDS = 2
HELD_LIMIT = 1024 * 1024


@dataclass
class _SendRecovery:
    """One resend allowance shared by a router and its nested provider calls."""

    state: dict
    resends: int = 0
    refused_prompts: list = field(default_factory=list)


_active_send = ContextVar('_active_send', default=None)


def stream_event(line: str) -> dict:
    try:
        event = json.loads(line.strip().removeprefix('data:').strip())
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def stream_event_state(text: str) -> tuple[_Overflow | None, bool]:
    """Return (explicit context error, visible content/end) for complete lines."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('data:'):
            line = line[5:].strip()
        if line == '[DONE]':
            return None, True
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        # Hosted tools can start and finish without any text delta. Only an empty
        # Responses prelude may be discarded before a context refusal.
        kind = str(event.get('type', ''))
        if as_dict(event.get('response')).get('output') or event.get('item') or event.get('output'):
            return None, True
        if kind and kind not in (*STREAM_PRELUDE, 'response.failed', 'error'):
            return None, True
        for choice in event.get('choices') or []:
            delta = choice.get('delta') or choice.get('message') or {}
            if any(value for key, value in delta.items() if key != 'role') or choice.get('finish_reason'):
                return None, True
        # Native Ollama and Responses events, before conversion if ever called there.
        message = as_dict(event.get('message'))
        if (
            message.get('content')
            or message.get('thinking')
            or message.get('tool_calls')
            or event.get('delta')
            or event.get('done')
        ):
            return None, True
        if event.get('error') or kind in {'error', 'response.failed'}:
            overflow = _overflow(event)
            return overflow, not overflow
    return None, False


async def run_with_context_retry(request, send):
    from open_webui.utils.context_compaction_v2 import (
        RequestUnchanged,
        is_internal_compaction,
        record_provider_rejection,
        record_provider_usage,
    )

    state = getattr(request.state, 'context_compaction', None)
    if not state or state.get('mode') != 'v2' or is_internal_compaction():
        return await send()
    recovery = _active_send.get()
    if recovery is None or recovery.state is not state:
        recovery = _SendRecovery(state)
    # A pipe can obtain several streams before reading any. Bind each response to
    # its own prepared request, even if another model was dispatched more recently.
    sent, fingerprint = {}, None

    def capture_response():
        nonlocal sent, fingerprint
        sent = as_dict(state.get('last_sent'))
        fingerprint = state.get('last_request_fingerprint')

    def bind_response():
        state['last_sent'] = sent
        state['last_request_fingerprint'] = fingerprint

    def can_retry():
        retried = recovery.resends
        # A second resend must have another prompt, which is known only for a refused request prepared here.
        return not retried or (retried < MAX_RESENDS and bool(sent) and not sent.get('accepted'))

    def record_usage(event):
        event = as_dict(event)
        usage = as_dict(event.get('usage') or as_dict(event.get('response')).get('usage') or event)
        if any(usage.get(key) for key in ('prompt_tokens', 'input_tokens', 'prompt_eval_count')):
            bind_response()
            record_provider_usage(state, usage)

    async def read_nested(body):
        # A streaming pipe runs while it is read. What it sends then is still nested in this send.
        while True:
            token = _active_send.set(recovery)
            before = recovery.resends
            try:
                chunk = await anext(body)
            except StopAsyncIteration:
                return
            finally:
                _active_send.reset(token)
            if recovery.resends != before:
                # A nested router recovered while producing this chunk. Its
                # usage belongs to the replacement, not the refused request.
                capture_response()
            yield chunk

    async def invoke(refusal=None):
        force = refusal is not None
        if force:
            recovery.resends += 1
            bind_response()
            state['refused_prompts'] = recovery.refused_prompts
            state['force'] = True
            record_provider_rejection(state, refusal.numbers, resend=recovery.resends)
            recovery.refused_prompts = state['refused_prompts']
        token = _active_send.set(recovery)
        try:
            result = await send()
        finally:
            capture_response()
            _active_send.reset(token)
            if force:
                state.pop('force', None)
                state.pop('rejected_send', None)
        record_usage(result)
        return result

    async def send_until_settled(refusal=None):
        """Resend a refused request while it can still be made different. Return the last answer."""
        response = failure = None
        while True:
            try:
                response, failure = await invoke(refusal), None
            except RequestUnchanged:
                if failure is not None:
                    raise failure from None
                if response is None:
                    raise
                return response
            except Exception as exc:
                # A failed preparation sent nothing. Its message may quote the summary provider.
                unsent = 'last_sent' in state and not state['last_sent']
                if unsent or not can_retry() or (refusal := _overflow(exc)) is None:
                    raise
                failure = exc
                continue
            if getattr(response, 'status_code', None) == 429:
                return response
            error = response_error(response)
            if not error and not isinstance(response, StreamingResponse) and state.get('last_sent'):
                # A pipe can fail on its own after this. That is no refusal of the request sent here.
                state['last_sent']['accepted'] = True
            if (
                not error
                or not can_retry()
                or (refusal := _overflow(response if isinstance(response, dict) else error)) is None
            ):
                return response

    response = await send_until_settled()
    if not isinstance(response, StreamingResponse):
        return response

    original = response
    cleaned = set()

    async def cleanup(item):
        if id(item) in cleaned:
            return
        cleaned.add(id(item))
        close = getattr(item.body_iterator, 'aclose', None)
        if close:
            await close()
        if item.background:
            await item.background()

    async def iterator():
        current = original
        try:
            while True:
                overflow, refused = None, ''
                held = []  # Chunks before the first visible event, or None once they are delivered.
                held_size = counted = 0
                tail = ''
                async for chunk in read_nested(aiter(current.body_iterator)):
                    text = chunk.decode('utf-8', errors='replace') if isinstance(chunk, bytes) else str(chunk)
                    *lines, tail = (tail + text).split('\n')
                    visible = False
                    for line in lines:
                        if '_tokens"' in line or '"prompt_eval_count"' in line:
                            record_usage(stream_event(line))
                        if held is None or visible or overflow:
                            continue
                        # An error JSON object may span network chunks. Only inspect complete lines.
                        overflow, visible = stream_event_state(line)
                        refused = line
                        if not any(name in line[:80] for name in STREAM_PRELUDE):
                            counted += len(line)
                    if held is None:
                        if len(tail) > PRELUDE_LIMIT:
                            tail = ''
                        yield chunk
                        continue
                    held.append(chunk)
                    held_size += len(text)
                    if overflow and can_retry():
                        break
                    if visible or overflow or counted > PRELUDE_LIMIT or held_size > HELD_LIMIT:
                        if visible:
                            sent['accepted'] = True
                        for buffered in held:
                            yield buffered
                        held = None
                else:
                    if held is not None and tail:
                        overflow, _ = stream_event_state(tail)
                        refused = tail
                    if not overflow:
                        sent['accepted'] = True
                    if not (overflow and held is not None and can_retry()):
                        for buffered in held or []:
                            yield buffered
                        return
                await cleanup(current)
                try:
                    current = await send_until_settled(overflow)
                except RequestUnchanged:
                    for buffered in held:
                        yield buffered
                    ended = any(line.removeprefix('data:').strip() == '[DONE]' for line in text.splitlines())
                    if refused.lstrip().startswith('data:') and not ended:
                        yield '\n\ndata: [DONE]\n\n'  # The rest of the refused stream was closed.
                    return
                if not isinstance(current, StreamingResponse):
                    error = response_error(current)
                    if error:
                        raise HTTPException(status_code=400, detail=error)
                    raise HTTPException(
                        status_code=502, detail='The provider did not return a stream after context recovery.'
                    )
        finally:
            if isinstance(current, StreamingResponse):
                await cleanup(current)
            await cleanup(original)

    return StreamingResponse(
        iterator(),
        status_code=original.status_code,
        headers={key: value for key, value in original.headers.items() if key.lower() != 'content-length'},
        media_type=original.media_type,
    )
