"""Overflow detection, per-send recovery and what one reply learns from its provider."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from fastapi import HTTPException
from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse

from open_webui.utils import context_compaction_v2 as v2
from open_webui.utils.context_compaction_dispatch import (
    HELD_LIMIT,
    PRELUDE_LIMIT,
    is_context_limit_error,
    response_error,
    run_with_context_retry,
    stated_limit,
)

CHAT_ID = '11111111-1111-1111-1111-111111111111'
OVERFLOW = {'error': {'code': 'context_length_exceeded', 'message': 'too long'}}


class MemoryStore:
    """The checkpoint store contract, without a database."""

    def __init__(self, messages, current_id, *, shared=False):
        self.messages, self.current_id, self.shared, self.checkpoints = messages, current_id, shared, []

    async def read_snapshot(self, _chat_id=None):
        return {
            'chat': {},
            'messages_map': copy.deepcopy(self.messages),
            'current_id': self.current_id,
            'owner_id': 'owner',
            'shared_history': self.shared,
        }

    async def list_checkpoints(self, *_args):
        return copy.deepcopy(self.checkpoints[::-1])

    async def latest_version(self, *_args):
        return len(self.checkpoints)

    async def save_checkpoint(self, data, *, expected_version):
        if expected_version != len(self.checkpoints) or not v2.source_refs_match(data['source_refs'], self.messages):
            return None
        self.checkpoints.append({**copy.deepcopy(data), 'version': expected_version + 1})
        return self.checkpoints[-1]


def tool_output(index, text):
    call = {'call_id': f'c{index}', 'status': 'completed'}
    return [
        {**call, 'type': 'function_call', 'id': f'f{index}', 'name': 'read', 'arguments': '{}'},
        {
            **call,
            'type': 'function_call_output',
            'id': f'o{index}',
            'output': [{'type': 'input_text', 'text': text}],
        },
    ]


def turns(count, words=400):
    """Finished question/answer turns followed by an open question."""
    messages, parent = {}, None
    for index in range(count):
        messages[f'u{index}'] = {
            'id': f'u{index}',
            'role': 'user',
            'parentId': parent,
            'content': f'QUESTION-{index} please check',
        }
        parent = f'u{index}'
        if index < count - 1:
            messages[f'a{index}'] = {
                'id': f'a{index}',
                'role': 'assistant',
                'parentId': parent,
                'content': f'ANSWER-{index} ' + 'some fact here ' * words,
            }
            parent = f'a{index}'
    return messages, parent


def tool_loop(rounds, words=400):
    """One question whose reply has already called ``rounds`` tools."""
    output = [item for i in range(rounds) for item in tool_output(i, f'RESULT-{i} ' + 'some fact here ' * words)]
    return {
        'u0': {'id': 'u0', 'role': 'user', 'parentId': None, 'content': 'REQUEST do the long task'},
        'a0': {'id': 'a0', 'role': 'assistant', 'parentId': 'u0', 'content': '', 'output': output},
    }


def engine(monkeypatch, store, user_id, *, window=20000, **settings):
    """A saved V2 chat with an in-memory store. ``events`` collects notices."""
    events = []

    async def emit(_metadata, kind, data):
        events.append((kind, data))

    monkeypatch.setattr(v2, 'emit_event', emit)
    monkeypatch.setattr(v2, 'load_stored_models', AsyncMock(return_value={}))
    monkeypatch.setattr(v2, 'get_checkpoint_store', lambda: store)
    options = {'recent_tokens': 3000, 'reminder_enabled': False, 'tool_budget_enabled': False, **settings}
    state = {
        'mode': 'v2',
        'settings': v2.CompactionSettings(mode='v2', **options),
        'chat_id': CHAT_ID,
        'user_message_id': user_id,
    }
    models = {'m': {'id': 'm', 'info': {'meta': {'context_window': window}}}}
    request = SimpleNamespace(
        state=SimpleNamespace(context_compaction=state, metadata={}, private_tool_context=[]),
        app=SimpleNamespace(state=SimpleNamespace(MODELS=models)),
    )
    return request, state, models, events


def replay(store):
    """Provider messages for the saved branch, as each round rebuilds them."""
    messages = []
    for message in v2.branch_messages(store.messages, store.current_id):
        identity = {'_context_message_id': message['id']}
        if not message.get('output'):
            messages.append({'role': message['role'], 'content': message['content'], **identity})
            continue
        for item in message['output']:
            if item['type'] == 'function_call':
                function = {'name': item['name'], 'arguments': item['arguments']}
                call = {'id': item['call_id'], 'type': 'function', 'function': function}
                messages.append({'role': 'assistant', 'content': '', 'tool_calls': [call], **identity})
            else:
                text = item['output'][0]['text']
                messages.append({'role': 'tool', 'tool_call_id': item['call_id'], 'content': text, **identity})
    return {'model': 'm', 'messages': messages}


async def prepare(request, store, models, **options):
    return await v2.prepare_v2_request(
        request, None, replay(store), {'message_id': store.current_id}, 'm', models, **options
    )


# --- detection -----------------------------------------------------------


@pytest.mark.parametrize(
    'message',
    [
        "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 tokens.",
        'The input token count (43200) exceeds the maximum number of tokens allowed (32000).',
        'input length and `max_tokens` exceed context limit: 190000 + 20000 > 200000',
        'prompt is too long: 210000 tokens > 200000 maximum. See https://example.test/docs/rate-limits',
        'Range of input length should be [1, 30720]',
        'Your request exceeded model token limit: 131072',
        'request (9000 tokens) exceeds the available context size (8192 tokens)',
        'Input is too long for requested model.',
        "You passed 9000 input tokens and requested 100 output tokens. However, the model's context length is only "
        '8192 tokens, resulting in a maximum input length of 8092 tokens.',
        "You passed 90000 input characters and requested 100 output tokens. However, the model's context length is only "
        '8192 tokens.',
    ],
)
def test_overflow_wording_is_found_in_every_envelope(message):
    nested = {'message': 'Provider returned error', 'metadata': {'raw': json.dumps({'error': {'message': message}})}}
    for error in (message, {'message': message}, {'error': {'message': message}}, json.dumps({'m': message}), nested):
        assert is_context_limit_error(error)
    # A proxy can relay the provider's JSON as text/plain.
    assert is_context_limit_error(response_error(PlainTextResponse(json.dumps({'error': message}), status_code=400)))


@pytest.mark.parametrize(
    'error',
    [
        {'code': 'rate_limit_exceeded', 'message': 'Limit 30000 tokens per min, requested 43000. Reduce your tokens.'},
        {'code': 429, 'message': 'Too many requests'},
        {'message': 'You exceeded your current quota, please check your plan'},
        {'message': 'max_tokens is too large: 200000. This model supports at most 16384 completion tokens'},
        {'message': 'Request body too large'},
        None,
    ],
)
def test_rate_output_and_size_errors_are_not_context_overflows(error):
    assert not is_context_limit_error(error)


@pytest.mark.parametrize(
    'message,numbers',
    [
        (
            "This model's maximum context length is 8192 tokens. However, you requested 10000 tokens (6000 in the "
            'messages, 4000 in the completion). Please reduce the length of the messages or completion.',
            {'limit': 8192, 'total': 10000},
        ),
        (
            "This endpoint's maximum context length is 32768 tokens. However, you requested about 43221 tokens "
            '(17267 of text input, 9570 of tool input, 16384 in the output).',
            {'limit': 32768, 'total': 43221},
        ),
        (
            "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 tokens.",
            {'limit': 8192, 'input': 9000},
        ),
        (
            "'max_tokens' or 'max_completion_tokens' is too large: 9000. This model's maximum context length is 8192 "
            'tokens and your request has 1000 input tokens (9000 > 8192 - 1000).',
            {'limit': 8192, 'input': 1000},
        ),
        (
            'The decoder prompt (length 5000) is longer than the maximum model length of 4096.',
            {'limit': 4096, 'input': 5000},
        ),
        (
            "Requested token count exceeds the model's maximum context length of 32768 tokens. You requested a total of "
            '40000 tokens: 8000 tokens from the input messages and 32000 tokens for the completion.',
            {'limit': 32768, 'total': 40000},
        ),
        (
            "The input (5000 tokens) is longer than the model's context length (4096 tokens).",
            {'limit': 4096, 'input': 5000},
        ),
        (
            "You passed 90000 input characters and requested 100 output tokens. However, the model's context length is "
            'only 8192 tokens.',
            {'limit': 8192},
        ),
        ('prompt is too long: 215000 tokens > 200000 maximum', {'limit': 200000, 'input': 215000}),
        (
            'input length and `max_tokens` exceed context limit: 190,000 + 32,000 > 200,000, decrease input length',
            {'limit': 200000, 'input': 190000},
        ),
        (
            'request (5000 tokens) exceeds the available context size (4096 tokens), try increasing it',
            {'limit': 4096, 'input': 5000},
        ),
        ('Your request exceeded model token limit: 8192 (requested: 9000)', {'limit': 8192, 'total': 9000}),
        (
            '`inputs` tokens + `max_new_tokens` must be <= 4096. Given: 4000 `inputs` tokens and 1000 `max_new_tokens`',
            {'limit': 4096, 'input': 4000},
        ),
        ('prompt_tokens (5000) must be less than max_seq_len (4096)', {'limit': 4096, 'input': 5000}),
        (
            'Prompt contains 40000 tokens, too large for model with 32768 maximum context length',
            {'limit': 32768, 'input': 40000},
        ),
        # These limits do not include the reply.
        (
            'Input tokens exceed the configured limit of 272000 tokens. Your messages resulted in 272577 tokens. '
            'Please reduce the length of the messages.',
            {'prompt_limit': 272000, 'input': 272577},
        ),
        (
            'The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).',
            {'prompt_limit': 1048576, 'input': 1200000},
        ),
        (
            'The input token count is 40000 but model only supports up to 32768.',
            {'prompt_limit': 32768, 'input': 40000},
        ),
        (
            "This model's maximum prompt length is 131072 but the request contains 150000 tokens.",
            {'prompt_limit': 131072, 'input': 150000},
        ),
        ('Range of input length should be [1, 30720]', {'prompt_limit': 30720}),
        ('prompt token count of 70000 exceeds the limit of 64000', {'prompt_limit': 64000, 'input': 70000}),
        ('context window exceeds limit (2013)', {}),  # An error code, not a limit.
        ('Input and output tokens exceed the configured limit of 8192 tokens. Context length exceeded.', {}),
        ('Input is too long for requested model.', {}),
    ],
)
def test_the_provider_numbers_are_read_from_every_envelope(message, numbers):
    raw = json.dumps({'error': {'message': message}})
    for error in (message, {'error': {'message': message}}, raw, f'data: {raw}', {'error': {'metadata': {'raw': raw}}}):
        assert is_context_limit_error(error) and stated_limit(error) == numbers


def test_llama_cpp_states_its_numbers_in_fields():
    message = 'the request exceeds the available context size, try increasing it'
    error = {'message': message, 'type': 'exceed_context_size_error', 'n_prompt_tokens': 5000, 'n_ctx': 4096}
    assert stated_limit({'error': error}) == {'limit': 4096, 'input': 5000}


def test_a_stated_limit_comes_only_from_the_error_of_a_response():
    """Instructions and tool descriptions that the provider repeats can mention limits too."""
    echo = {'instructions': 'The context length is 1024.'}
    error = {'message': "This model's maximum context length is 8192 tokens."}
    for body in ({**echo, 'error': error}, {'type': 'response.failed', 'response': {**echo, 'error': error}}):
        assert stated_limit(body) == {'limit': 8192}
    # Some servers put a title there, and the text next to it.
    assert stated_limit({**echo, 'error': 'Bad Request', **error}) == {'limit': 8192}
    assert stated_limit({'type': 'response.failed', 'response': {**echo, 'error': 'Prompt is too long.'}}) == {}


# --- resends of one provider send ----------------------------------------


def retry_request():
    return SimpleNamespace(state=SimpleNamespace(context_compaction={'mode': 'v2'}))


def stream(*lines):
    async def body():
        for line in lines:
            yield line

    return StreamingResponse(body())


async def read(response):
    return ''.join([str(chunk) async for chunk in response.body_iterator])


@pytest.mark.asyncio
async def test_every_send_of_a_reply_can_recover():
    request = retry_request()
    for _ in range(3):
        send = AsyncMock(side_effect=[JSONResponse(OVERFLOW, 400), {'choices': []}])
        assert await run_with_context_retry(request, send) == {'choices': []}
        assert send.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
async def test_router_models_share_the_allowance_of_the_outer_send(streaming):
    request = retry_request()
    failure = f'data: {json.dumps(OVERFLOW)}\n\n'
    provider = AsyncMock(side_effect=lambda: stream(failure) if streaming else JSONResponse(OVERFLOW, 400))

    async def route():
        return await run_with_context_retry(request, provider)

    response = await run_with_context_retry(request, route)
    if streaming:
        assert 'context_length_exceeded' in await read(response)
    assert provider.await_count == 2


@pytest.mark.asyncio
async def test_a_router_that_tries_several_models_shares_one_allowance():
    request = retry_request()
    provider = AsyncMock(side_effect=lambda: JSONResponse(OVERFLOW, 400))

    async def route():
        for _ in range(3):
            response = await run_with_context_retry(request, provider)
        return response

    await run_with_context_retry(request, route)
    assert provider.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('prelude', [100, PRELUDE_LIMIT + 5000])
async def test_responses_stream_failure_recovers_behind_a_large_prelude(prelude):
    created = {'type': 'response.created', 'response': {'instructions': 'x' * prelude}}
    failed = {'type': 'response.failed', 'response': {'error': OVERFLOW['error']}}
    first = stream(f'data: {json.dumps(created)}\n\n', f'data: {json.dumps(failed)}\n\n')
    second = stream('data: {"type":"response.output_text.delta","delta":"ok"}\n\n')
    send = AsyncMock(side_effect=[first, second])
    text = await read(await run_with_context_retry(retry_request(), send))
    assert send.await_count == 2 and '"ok"' in text and 'response.failed' not in text


@pytest.mark.asyncio
async def test_unterminated_stream_error_recovers():
    send = AsyncMock(side_effect=[stream(f'data: {json.dumps(OVERFLOW)}'), stream('data: [DONE]\n\n')])
    assert await read(await run_with_context_retry(retry_request(), send)) == 'data: [DONE]\n\n'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'event',
    [
        {'type': 'error', 'code': 'rate_limit_exceeded', 'message': 'Rate limit reached', 'param': None},
        {'type': 'response.failed', 'response': {'error': {'code': 'server_error', 'message': 'oops'}}},
    ],
)
async def test_other_stream_errors_are_forwarded_unchanged(event):
    line = f'data: {json.dumps(event)}\n\n'
    send = AsyncMock(return_value=stream(line))
    assert await read(await run_with_context_retry(retry_request(), send)) == line
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_held_prelude_is_bounded():
    created = 'data: ' + json.dumps({'type': 'response.created', 'response': {'instructions': 'x' * HELD_LIMIT}})
    delivered = []

    async def body():
        yield created + '\n\n'
        delivered.append('second')
        yield 'data: {"type":"response.in_progress"}\n\n'

    response = await run_with_context_retry(retry_request(), AsyncMock(return_value=StreamingResponse(body())))
    first = await anext(response.body_iterator)
    assert first.startswith('data: ') and not delivered
    await response.body_iterator.aclose()


# --- what a reply learns -------------------------------------------------


def sent(**values):
    known = {'model': 'm', 'prompt': 'p', 'tokens': 1000, 'output': 200, 'size': 1200, 'threshold': 1500}
    return {**known, 'comparable': True, **values}


def test_rejection_lowers_the_trigger_and_never_the_input_budget():
    budget = v2.Budget(10000, 9500, 9000, 8900, 500, 1000)
    state = {'last_sent': sent(size=6000)}
    v2.record_provider_rejection(state)
    learned = v2.learned_budget(budget, state, 'm')
    assert learned.threshold == 6000 * 9 // 10 - 500
    assert (learned.context_window, learned.input_budget) == (10000, 9000)
    assert v2.learned_budget(budget, state, 'other') == budget
    v2.record_provider_rejection({**state, 'last_sent': sent(size=8000)})
    assert v2.learned_budget(budget, state, 'm').threshold == learned.threshold


def test_rejection_and_undercount_are_not_applied_twice():
    budget = v2.Budget(128000, 121600, 121600, 115200, 0, 12800)
    state = {'undercount': {'m': 1.4}, 'observed_limits': {'m': 92000}}
    assert v2.learned_budget(budget, state, 'm').threshold == 82285  # The refused size is an estimate already.
    state['observed_limits']['m'] = 80000
    assert v2.learned_budget(budget, state, 'm').threshold == 72000


@pytest.mark.asyncio
@pytest.mark.parametrize('real,ratio', [(12000, 1), (20000, 1.4)])
async def test_a_wrong_window_is_refused_once_per_reply(monkeypatch, real, ratio):
    # The configured window is 40000. Later rounds compact before the real limit.
    store = MemoryStore(tool_loop(1), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0', window=40000)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    refused = 0

    async def send():
        nonlocal refused
        body = await prepare(request, store, models, force=bool(state.get('force')))
        tokens = int(v2.estimate_payload_tokens(body) * ratio)
        if tokens > real:
            refused += 1
            return JSONResponse(OVERFLOW, 400)
        return {'choices': [], 'usage': {'prompt_tokens': tokens}}

    for index in range(1, 50):
        assert await run_with_context_retry(request, send) == {'choices': [], 'usage': ANY}
        store.messages['a0']['output'] += tool_output(index, f'RESULT-{index} ' + 'some fact here ' * 200)
    assert refused == 1


@pytest.mark.asyncio
async def test_streamed_responses_usage_teaches_too():
    request = retry_request()
    state = request.state.context_compaction
    state.update(last_request_fingerprint='x', last_sent=sent())
    done = {'type': 'response.completed', 'response': {'usage': {'input_tokens': 1300, 'output_tokens': 5}}}
    await read(await run_with_context_retry(request, AsyncMock(return_value=stream(f'data: {json.dumps(done)}\n\n'))))
    assert state['undercount'] == {'m': 1.3}


@pytest.mark.asyncio
async def test_failed_preparation_is_not_a_provider_refusal(monkeypatch):
    messages = tool_loop(4)
    store = MemoryStore(messages, 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0')
    sent = []

    async def send():
        sent.append(await prepare(request, store, models))
        return {}

    await run_with_context_retry(request, send)
    # The next round needs compaction, and every summary meets a smaller window than excerpts can use.
    messages['u0']['content'] = 'REQUEST ' + 'some fact here ' * 6320
    messages['a0']['output'] += tool_output(9, 'RESULT-9')
    refusal = v2.SummaryContextLimitError("This model's maximum context length is 8192 tokens.")
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=refusal))
    with pytest.raises(HTTPException, match='maximum context length'):
        await run_with_context_retry(request, send)
    assert len(sent) == 1 and 'observed_limits' not in state
    assert v2.generate_summary.await_count == 1


@pytest.mark.parametrize(
    'values,usage,ratio',
    [
        ({}, 1250, 1.25),
        ({}, 9000, v2.MAX_UNDERCOUNT),
        ({}, 600, 1),  # An overcount never delays compaction.
        ({'tokens': 700}, 1400, None),  # Small requests are mostly fixed overhead.
        ({'comparable': False}, 1250, None),
    ],
)
def test_provider_usage_teaches_a_bounded_undercount(values, usage, ratio):
    state = {'last_request_fingerprint': 'x', 'last_sent': sent(**values)}
    v2.record_provider_usage(state, {'prompt_tokens': usage})
    assert state.get('undercount', {}).get('m') == ratio


def test_media_and_hosted_tools_teach_nothing():
    image = {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'https://example.test/a.png'}}]}
    assert v2.has_unmeasured_input({'messages': [image]})
    assert v2.has_unmeasured_input({'messages': [], 'tools': [{'type': 'web_search'}]})
    assert not v2.has_unmeasured_input({'messages': [{'role': 'user', 'content': 'x'}], 'tools': [{'function': {}}]})
    state = {'last_sent': sent(comparable=False)}
    v2.record_provider_rejection(state)
    assert not state.get('observed_limits') and state['rejected_send']['size'] == 1200


# --- the forced resend ---------------------------------------------------


async def overflow_once(request, store, models, monkeypatch, summary='Finished work so far.'):
    """First send rejected by the provider, then whatever recovery sends."""
    bodies = []
    summarize = AsyncMock(return_value=summary) if isinstance(summary, str) else AsyncMock(side_effect=summary)
    monkeypatch.setattr(v2, 'generate_summary', summarize)

    async def send():
        force = bool(request.state.context_compaction.get('force'))
        bodies.append(await prepare(request, store, models, force=force))
        return JSONResponse(OVERFLOW, 400) if len(bodies) == 1 else {'choices': []}

    await run_with_context_retry(request, send)
    return bodies, summarize


@pytest.mark.asyncio
async def test_recovery_keeps_the_results_the_model_never_saw(monkeypatch):
    store = MemoryStore(tool_loop(12), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0', window=40000)
    (first, second), _ = await overflow_once(request, store, models, monkeypatch)
    text = json.dumps(second)
    assert 'RESULT-11' in text and 'RESULT-0 ' not in text
    assert v2.estimate_payload_tokens(second) <= v2.estimate_payload_tokens(first) // 2
    assert 'rejected_send' not in state and state['observed_limits']['m'] == v2.estimate_payload_tokens(first)


@pytest.mark.asyncio
async def test_recovery_compacts_everything_when_the_new_result_is_too_large(monkeypatch):
    messages = tool_loop(3)
    messages['a0']['output'] += tool_output(9, 'RESULT-9 ' + 'some fact here ' * 4000)
    store = MemoryStore(messages, 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=40000)
    (_, second), _ = await overflow_once(request, store, models, monkeypatch)
    assert 'RESULT-9' not in json.dumps(second)


@pytest.mark.asyncio
async def test_recovery_without_a_summary_sends_excerpts(monkeypatch):
    store = MemoryStore(tool_loop(12), 'a0')
    request, _, models, events = engine(monkeypatch, store, 'u0', window=40000)
    (first, second), _ = await overflow_once(
        request, store, models, monkeypatch, v2.CompactionFailure('Summary model failed')
    )
    assert v2.estimate_payload_tokens(second) < v2.estimate_payload_tokens(first) // 2
    assert 'could not be summarized' in json.dumps(second) and not store.checkpoints
    assert events[-2][1]['error'] and events[-2][1]['shortened']


@pytest.mark.asyncio
@pytest.mark.parametrize('accepted', [0, 8000, 40000])
async def test_recovery_returns_only_recent_history_of_an_accepted_size(monkeypatch, accepted):
    """The real window may be far below half of what was refused."""
    messages, current = turns(40)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=262144, recent_tokens=20000)
    state['settings'] = state['settings'].model_copy(update={'summary_output_percent': 1})
    if accepted:
        state['last_request_fingerprint'] = 'earlier send of this reply'
        state['last_sent'] = sent(size=accepted, tokens=accepted)
        v2.record_provider_usage(state, {'prompt_tokens': accepted})
    (first, second), _ = await overflow_once(request, store, models, monkeypatch)
    half = v2.estimate_payload_tokens(first) // 2
    size, text = v2.estimate_payload_tokens(second), json.dumps(second)
    # The last answer always returns, because the next question may refer to it.
    assert 'ANSWER-38 ' in text and size <= (accepted or 3000)
    assert ('ANSWER-37 ' in text) == bool(accepted) and size <= half
    assert not accepted or size > min(accepted, half) - 6000


@pytest.mark.asyncio
@pytest.mark.parametrize('accepted,kept', [(0, False), (14000, True)])
async def test_a_large_earlier_answer_returns_only_when_its_size_is_proven(monkeypatch, accepted, kept):
    """Half of the refused size can still be far above the real window. A working resend matters more."""
    messages, current = turns(4, words=3300)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=65536, recent_tokens=20000)
    if accepted:
        state['accepted_sizes'] = {'m': accepted}
    (first, second), _ = await overflow_once(request, store, models, monkeypatch)
    assert 29000 < v2.estimate_payload_tokens(first) < 31000
    assert ('ANSWER-2 ' in json.dumps(second)) == kept and v2.estimate_payload_tokens(second) < (accepted or 8192)


@pytest.mark.asyncio
@pytest.mark.parametrize('accepted,low,high', [(0, 5000, 6000), (4000, 5000, 6000), (8000, 7000, 8000)])
async def test_an_excerpt_resend_prefers_a_proven_size(monkeypatch, accepted, low, high):
    messages, current = turns(90, words=80)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=262144)
    state['accepted_sizes'] = {'m': accepted}
    failure = v2.CompactionFailure('Summary model failed')
    (first, second), _ = await overflow_once(request, store, models, monkeypatch, failure)
    assert 20000 < v2.estimate_payload_tokens(first) < 24000
    assert low < v2.estimate_payload_tokens(second) <= high


def test_usage_reported_with_a_refusal_is_not_an_accepted_size():
    state = {'last_request_fingerprint': 'x', 'accepted_sizes': {'m': 9000, 'other': 9000}}
    state['last_sent'] = sent(size=24000, tokens=24000)
    v2.record_provider_usage(state, {'input_tokens': 24000})
    assert state['accepted_sizes'] == {'m': 24000, 'other': 9000}
    v2.record_provider_rejection(state)
    assert state['accepted_sizes'] == {'m': 9000, 'other': 9000}


@pytest.mark.asyncio
async def test_the_resend_carries_no_reminder(monkeypatch):
    messages, current = turns(26)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=40000, reminder_enabled=True)
    # Every size is within the reminder distance of this trigger.
    state['settings'] = state['settings'].model_copy(update={'reminder_percent': 90})
    (first, second), _ = await overflow_once(request, store, models, monkeypatch)
    assert first['messages'][-1]['role'] == 'system' and second['messages'][-1]['role'] == 'user'
    # Later sends of the reply do not reach the refused size only because of a reminder.
    limit = state['observed_limits']['m']
    store.messages, store.current_id = turns(1)
    state['user_message_id'] = store.current_id
    store.messages['u0']['content'] += ' more' * (limit - v2.estimate_payload_tokens(replay(store)) - 30)
    assert await prepare(request, store, models) == replay(store)
    # A resend that continues from another reply's checkpoint is no longer forced, but still a resend.
    store.messages, store.current_id = turns(1)
    state['rejected_send'] = {'model': 'm', 'size': limit}  # Used only when forced.
    assert await prepare(request, store, models) == replay(store)
    del state['rejected_send']
    assert (await prepare(request, store, models))['messages'][-1]['role'] == 'system'


@pytest.mark.asyncio
@pytest.mark.parametrize('window,count,words,question', [(40000, 26, 400, 0), (262144, 90, 80, 2700)])
async def test_an_excerpt_resend_is_at_most_half_of_what_was_refused(monkeypatch, window, count, words, question):
    messages, current = turns(count, words)
    messages[current]['content'] += ' some fact here' * question  # Alone more than a quarter.
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=window, recent_tokens=20000)
    failure = v2.CompactionFailure('Summary model failed')
    (first, second), _ = await overflow_once(request, store, models, monkeypatch, failure)
    assert 'could not be summarized' in json.dumps(second)
    assert v2.estimate_payload_tokens(second) <= v2.estimate_payload_tokens(first) // 2


@pytest.mark.asyncio
@pytest.mark.parametrize('history', [26, 1])
async def test_a_refused_size_is_not_sent_again_when_it_can_be_smaller(monkeypatch, history):
    messages, current = turns(history)
    messages[current]['content'] += ' some fact here' * 300
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=100000)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=v2.CompactionFailure('Summary model failed')))
    size = v2.estimate_payload_tokens(replay(store))
    v2.observe_limit(state, 'm', size)
    result = await prepare(request, store, models)
    if history > 1:
        assert v2.estimate_payload_tokens(result) < size * 9 // 10
    else:
        # Nothing older can be shortened. Only the provider may refuse a request within B.
        assert result == replay(store)


# --- a second resend, and the reply limit --------------------------------


def provider(request, store, models, window, *, stated=False, streaming=False, density=1, overhead=0, **params):
    """A provider that refuses input plus reply limit above ``window``, and the bodies it saw.

    ``stated`` is what its error says: the window and its count (True), only the window (limit),
    or a limit of the prompt alone, with a count (prompt) or without one (range).
    """
    bodies, state = [], request.state.context_compaction

    async def send():
        payload = {**replay(store), **params}
        body = await v2.prepare_v2_request(
            request, None, payload, {'message_id': store.current_id}, 'm', models, force=bool(state.get('force'))
        )
        bodies.append(body)
        tokens = int(v2.estimate_payload_tokens(body) * density) + overhead
        reply = body.get('max_tokens', 0)
        if tokens + (0 if stated in {'prompt', 'range'} else reply) <= window:
            return {'choices': []}
        text = {
            False: 'The prompt is too long.',
            True: f"This model's maximum context length is {window} tokens. However, you requested {tokens + reply} "
            f'tokens ({tokens} in the messages, {reply} in the completion).',
            'limit': f"You passed 90000 input characters. However, the model's context length is only {window} tokens.",
            'prompt': f"This model's maximum prompt length is {window} but the request contains {tokens} tokens.",
            'range': f'Range of input length should be [1, {window}]',
        }[stated]
        error = {'error': {'message': text}}
        return stream(f'data: {json.dumps(error)}\n\n') if streaming else JSONResponse(error, 400)

    return send, bodies


def prompts(bodies):
    return [json.dumps(body['messages']) for body in bodies]


@pytest.mark.asyncio
async def test_a_second_resend_reaches_a_window_far_below_the_configured_one(monkeypatch):
    messages, current = turns(40)
    messages[current]['content'] += ' some fact here' * 1000
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=262144, recent_tokens=20000)
    # The first summary is too long for the real window, which this provider does not state.
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=['fact ' * 9000, 'Earlier work.']))
    send, bodies = provider(request, store, models, 8000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == len(set(prompts(bodies))) == 3


@pytest.mark.asyncio
async def test_there_is_no_third_resend(monkeypatch):
    messages, current = turns(40)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=262144, recent_tokens=20000)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=['fact ' * n for n in (9000, 3000, 500, 50)]))
    send, bodies = provider(request, store, models, 10)
    response = await run_with_context_retry(request, send)
    assert is_context_limit_error(response_error(response))
    assert len(bodies) == len(set(prompts(bodies))) == 3
    assert not state.get('force') and 'rejected_send' not in state


@pytest.mark.asyncio
@pytest.mark.parametrize('params,sends', [({}, 1), ({'max_tokens': 8000}, 2)])
async def test_the_same_prompt_is_sent_again_only_with_a_lower_reply_limit(monkeypatch, params, sends):
    """One question is all there is. A second resend would repeat it."""
    messages, current = turns(1)
    messages[current]['content'] += ' some fact here' * 1000
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=40000)
    send, bodies = provider(request, store, models, 1000, **params)
    response = await run_with_context_retry(request, send)
    assert is_context_limit_error(response_error(response))  # The provider's own error reaches the user.
    assert len(bodies) == sends and len(set(prompts(bodies))) == 1
    limits = [body.get('max_tokens', 0) for body in bodies]
    assert limits == sorted(set(limits), reverse=True)


@pytest.mark.asyncio
async def test_an_unchanged_request_keeps_the_original_failure(monkeypatch):
    messages, current = turns(1)
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current)
    send, bodies = provider(request, store, models, 1, streaming=True)
    text = await read(await run_with_context_retry(request, send))
    assert text.count('The prompt is too long.') == 1 and len(bodies) == 1
    assert text.endswith('\n\ndata: [DONE]\n\n')  # A complete event stream for API clients.

    async def ended():
        await send()
        return stream(f'data: {json.dumps(OVERFLOW)}\n\ndata: [DONE]\n\n')

    assert (await read(await run_with_context_retry(request, ended))).count('[DONE]') == 1
    bodies.pop()

    async def quoted():
        await send()
        return stream(f'data: {json.dumps({**OVERFLOW, "instructions": "Finish with [DONE]"})}\n\n')

    assert (await read(await run_with_context_retry(request, quoted))).endswith('\n\ndata: [DONE]\n\n')
    bodies.pop()

    failure = HTTPException(400, OVERFLOW)

    async def raising():
        await send()
        raise failure

    with pytest.raises(HTTPException) as caught:
        await run_with_context_retry(request, raising)
    assert caught.value is failure and len(bodies) == 2

    # A router must not spend another resend on it either.
    async def route():
        return await run_with_context_retry(request, send)

    assert 'too long' in await read(await run_with_context_retry(request, route)) and len(bodies) == 3


@pytest.mark.asyncio
async def test_a_streaming_pipe_cannot_repeat_without_end():
    """It runs while its stream is read, and its own helper call must not reset the count."""
    request, runs = retry_request(), []

    async def helper():
        return await run_with_context_retry(request, AsyncMock(return_value={'choices': []}))

    async def pipe():
        async def body():
            runs.append(await helper())
            assert len(runs) < 9
            yield f'data: {json.dumps(OVERFLOW)}\n\n'

        return StreamingResponse(body())

    assert 'context_length_exceeded' in await read(await run_with_context_retry(request, pipe))
    assert len(runs) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'answer',
    [
        None,
        'data: {"choices": [{"delta": {"content": "hi"}}]}\n\n',
        'data: {"type": "response.completed", "response": {"output": []}}\n\n',
    ],
)
async def test_a_failure_after_an_accepted_send_is_not_blamed_on_it(monkeypatch, answer):
    store = MemoryStore(*turns(1))
    request, state, models, _ = engine(monkeypatch, store, 'u0')
    send, _ = provider(request, store, models, 9000)

    async def helper():
        response = await send()
        return stream(answer) if answer else response

    own = AsyncMock(side_effect=[JSONResponse(OVERFLOW, 400), {'choices': ['ok']}, *[JSONResponse(OVERFLOW, 400)] * 3])

    async def pipe():
        response = await run_with_context_retry(request, helper)
        # A pipe can stop reading after the first chunk.
        assert (await anext(response.body_iterator) == answer) if answer else (response == {'choices': []})
        return await own()

    assert await run_with_context_retry(request, pipe) == {'choices': ['ok']}
    assert 'observed_limits' not in state and 'output_caps' not in state
    # Its prompt is unknown here, so it cannot be shown to differ for a second resend.
    assert is_context_limit_error(response_error(await run_with_context_retry(request, pipe)))
    assert own.await_count == 4


@pytest.mark.asyncio
async def test_a_stated_limit_comes_only_from_the_error(monkeypatch):
    messages, current = turns(20)
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=40000)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    tools = [{'type': 'function', 'description': 'Its limit is 1000 rows. The context length is 2000.'}]
    error = {'code': 'context_length_exceeded', 'message': 'Your input exceeds the context window of this model.'}
    failed = {'type': 'response.failed', 'response': {'error': error, 'tools': tools}}
    sends = []

    async def send():
        sends.append(await prepare(request, store, models, force=bool(state.get('force'))))
        return stream(f'data: {json.dumps(failed)}\n\n' if len(sends) == 1 else 'data: [DONE]\n\n')

    assert await read(await run_with_context_retry(request, send)) == 'data: [DONE]\n\n'
    assert len(sends) == 2 and not state.get('stated_limits')


@pytest.mark.asyncio
@pytest.mark.parametrize('stated', [False, True])
async def test_a_reply_limit_that_does_not_fit_is_lowered_for_the_rest_of_the_reply(monkeypatch, stated):
    messages = tool_loop(1)
    store = MemoryStore(messages, 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    summarize = AsyncMock(return_value='Earlier work.')
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    send, bodies = provider(request, store, models, 16000, stated=stated, max_tokens=32768)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert [body['messages'] for body in bodies] == [replay(store)['messages']] * 2 and not summarize.await_count
    used = v2.estimate_payload_tokens(bodies[1])
    # A stated window is used up to a small margin. An unknown one leaves the reply an eighth of what was refused.
    low, high = (15000 - used, 15200 - used) if stated else (4000, 4400)
    assert low <= bodies[1]['max_tokens'] <= high
    for index in range(1, 8):
        messages['a0']['output'] += tool_output(index, f'RESULT-{index} ' + 'some fact here ' * 400)
        assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == 9 and all(body['max_tokens'] >= 1000 for body in bodies)


@pytest.mark.asyncio
@pytest.mark.parametrize('name,key', [('thinking', 'budget_tokens'), ('reasoning', 'max_tokens')])
async def test_the_thinking_limit_follows_the_reply_limit(monkeypatch, name, key):
    store = MemoryStore(tool_loop(1), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    send, bodies = provider(request, store, models, 16000, stated=True, max_tokens=32768, **{name: {key: 30000}})
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert bodies[0][name] == {key: 30000} and bodies[1]['max_tokens'] > 13900
    # The answer keeps the 2768 tokens that were left for it.
    assert bodies[1][name] == {key: bodies[1]['max_tokens'] - 2768}
    # Without a reply limit there is nothing to lower.
    store = MemoryStore(tool_loop(12), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, 14000, stated=True, **{name: {key: 9000}})
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert [body[name] for body in bodies] == [{key: 9000}] * 2
    # With enough room both limits are the configured ones.
    store = MemoryStore(tool_loop(12), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    options = {'max_tokens': 8000, name: {key: 6000}}
    send, bodies = provider(request, store, models, 20000, stated=True, **options)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert [{key: body[key] for key in options} for body in bodies] == [options] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize('density,overhead,low', [(1.4, 0, 5000), (1, 400, 12000)])
async def test_a_stated_window_is_converted_to_this_estimate(monkeypatch, density, overhead, low):
    """A denser tokenizer and a server's own system prompt are different: only one grows with the prompt."""
    store = MemoryStore(tool_loop(1, words=1400 if density > 1 else 5), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    summarize = AsyncMock(return_value='Earlier work.')
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    options = {'stated': True, 'density': density, 'overhead': overhead, 'max_tokens': 16000}
    send, bodies = provider(request, store, models, 16000, **options)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == 2 and bodies[1]['max_tokens'] >= low and not summarize.await_count


def test_a_denser_tokenizer_still_leaves_a_usable_target():
    for density in (1.4, 3):
        state = {'last_sent': sent(tokens=40000, output=0, size=40000)}
        v2.record_provider_rejection(state, {'limit': 16000, 'input': int(40000 * density)})
        assert state['rejected_send']['known']
        assert state['rejected_send']['aim'] == int(16000 / density) * 95 // 100


@pytest.mark.asyncio
@pytest.mark.parametrize('stated,density', [('prompt', 1), ('range', 1), ('range', 1.4)])
@pytest.mark.parametrize('carried', [True, False])
async def test_a_limit_of_the_prompt_alone_keeps_the_reply_limit(monkeypatch, stated, density, carried):
    """Nothing is subtracted for a reply, also when its limit is only known here and not in the request."""
    store = MemoryStore(tool_loop(12), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    summarize = AsyncMock(return_value='Earlier work.')
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    models['m']['info']['params'] = {'max_tokens': 30000}
    options = {'max_tokens': 30000} if carried else {}
    send, bodies = provider(request, store, models, 14000, stated=stated, density=density, **options)
    for index in range(12, 28):
        assert await run_with_context_retry(request, send) == {'choices': []}
        store.messages['a0']['output'] += tool_output(index, f'RESULT-{index} ' + 'some fact here ' * 400)
        assert f'RESULT-{index - 1} ' in json.dumps(bodies[-1])
    # Later rounds compact before they reach the limit. A denser tokenizer that is not stated takes one more refusal.
    assert len(bodies) == (17 if density == 1 else 18)
    assert {body.get('max_tokens') for body in bodies} == {options.get('max_tokens')}
    assert summarize.await_count <= 4


@pytest.mark.asyncio
async def test_a_prompt_that_cannot_shrink_is_not_resent_for_a_limit_of_the_prompt(monkeypatch):
    messages, current = turns(1)
    messages[current]['content'] += ' some fact here' * 1700
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=40000)
    send, bodies = provider(request, store, models, 4000, stated='prompt', max_tokens=4000)
    response = await run_with_context_retry(request, send)
    assert 'maximum prompt length is 4000' in json.dumps(response_error(response))
    assert len(bodies) == 1  # Another reply limit cannot help here.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'limit,window,reply', [(1000, 29015, 256), (4000, 30515, 500), (8000, 30515, 1000), (32000, 32768, 1742)]
)
async def test_a_prompt_that_cannot_shrink_gets_a_much_smaller_reply(monkeypatch, limit, window, reply):
    """There is one attempt, and only the reply limit can change. One token less would be refused again."""
    messages, current = turns(1)
    messages[current]['content'] += ' some fact here' * 9500
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=131072)
    send, bodies = provider(request, store, models, window, max_tokens=limit)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert [body['max_tokens'] for body in bodies] == [limit, reply]


@pytest.mark.asyncio
@pytest.mark.parametrize('rounds,words,density', [(4, 600, 1.45), (12, 400, 1.3), (1, 1400, 1.4)])
async def test_a_window_stated_without_a_count_is_not_filled(monkeypatch, rounds, words, density):
    """The estimate can be too low, and nothing in the error says so."""
    store = MemoryStore(tool_loop(rounds, words=words), 'a0')
    request, _, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, 16384, stated='limit', density=density, max_tokens=16000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == 2 and bodies[1]['max_tokens'] == 16384 * 95 // 100 // 4


@pytest.mark.asyncio
@pytest.mark.parametrize('history,words,window,density', [(12, 4600, 16384, 1), (1, 1800, 8192, 1.2)])
async def test_a_reply_never_exceeds_a_window_stated_without_a_count(monkeypatch, history, words, window, density):
    messages, current = turns(history)
    messages[current]['content'] += ' some fact here' * words
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=131072)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, window, stated='limit', density=density, max_tokens=8000)
    assert await run_with_context_retry(request, send) == {'choices': []} and len(bodies) == 2


def test_a_limit_of_the_prompt_alone_replaces_what_was_learned_with_the_reply():
    state = {'last_sent': sent(tokens=20000, output=8000, size=28000), 'observed_limits': {'m': 15000, 'n': 9000}}
    state |= {'output_caps': {'m': 3000}, 'stated_limits': {'m': 14999}, 'accepted_sizes': {'m': 14000}}
    v2.record_provider_rejection(state, {'prompt_limit': 16000, 'input': 20000})
    assert state['rejected_send']['aim'] == 15200 and state['observed_limits'] == {'m': 15201, 'n': 9000}
    assert (state['output_caps'], state['accepted_sizes']) == ({}, {'m': 0})
    assert [v2.counted_output(state, model, 8000) for model in 'mn'] == [0, 8000]
    # Another provider behind the same model can count both.
    v2.record_provider_rejection(state, {'limit': 16000, 'total': 28000})
    assert v2.counted_output(state, 'm', 8000) == 8000 and state['output_caps'] == {'m': 3800}


@pytest.mark.asyncio
@pytest.mark.parametrize('stated', [False, True])
async def test_an_image_after_a_stated_window_does_not_undo_the_lower_reply_limit(monkeypatch, stated):
    """It can cost far more than its allowance, so the stated window is not filled around it."""
    store = MemoryStore(tool_loop(3), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, 32768, stated=stated, max_tokens=32000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    sizes = [body['max_tokens'] for body in bodies]
    monkeypatch.setattr(v2, 'has_unmeasured_input', lambda _payload: True)
    send, bodies = provider(request, store, models, 32768, stated=stated, overhead=9000, max_tokens=32000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == 1 and bodies[0]['max_tokens'] == state['output_caps']['m'] <= sizes[1]


def test_a_refusal_below_the_stated_window_ends_the_filling():
    state = {'last_sent': sent(tokens=5000, output=32000, size=37000)}
    v2.record_provider_rejection(state, {'limit': 32768, 'input': 5000})
    assert state['stated_limits'] == {'m': 31129}
    state['last_sent'] = sent(tokens=9000, output=22000, size=31000)
    v2.record_provider_rejection(state, {}, resend=2)
    assert state['stated_limits'] == {'m': 0} and state['output_caps'] == {'m': 31000 // 2 // 4}
    assert state['observed_limits'] == {'m': 31000}


@pytest.mark.asyncio
async def test_a_router_does_not_return_to_a_model_that_refused_the_same_prompt(monkeypatch):
    store = MemoryStore(*turns(1))
    request, state, models, _ = engine(monkeypatch, store, 'u0')
    models['n'], tried = models['m'], []

    async def route():
        model = 'mn'[len(tried) % 2]
        force = bool(state.get('force'))
        await v2.prepare_v2_request(request, None, {**replay(store), 'model': model}, {}, model, models, force=force)
        tried.append(model)
        return JSONResponse(OVERFLOW, 400)

    assert is_context_limit_error(response_error(await run_with_context_retry(request, route)))
    assert tried == ['m', 'n']


@pytest.mark.asyncio
async def test_a_lower_reply_limit_does_not_move_the_input_budget(monkeypatch):
    store = MemoryStore(tool_loop(12), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0')
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, 10000, stated=True, max_tokens=8000)
    budgets = []

    async def observed():
        response = await send()
        budgets.append(state['last_usage']['input_budget'])
        return response

    assert await run_with_context_retry(request, observed) == {'choices': []}
    assert len(bodies) == 2 and budgets == [11000, 11000]


@pytest.mark.asyncio
async def test_no_prompt_is_repeated_after_a_different_one(monkeypatch):
    """The shorter resend can fail too. The first prompt is no alternative then."""
    store = MemoryStore(*turns(1))
    request, state, _, _ = engine(monkeypatch, store, 'u0')
    prompts = iter(['first', 'shorter', 'first'])
    monkeypatch.setattr(v2, 'prompt_fingerprint', lambda _payload: next(prompts))
    send, bodies = provider(request, store, {'m': {'info': {'meta': {'context_window': 20000}}}}, 1)
    assert is_context_limit_error(response_error(await run_with_context_retry(request, send)))
    assert len(bodies) == 2 and state['refused_prompts'] == [('m', 'first'), ('m', 'shorter')]
    prompts = iter(['first', 'shorter', 'another', 'last'])  # The next send starts again.
    assert is_context_limit_error(response_error(await run_with_context_retry(request, send)))
    assert len(bodies) == 5


@pytest.mark.asyncio
async def test_a_guess_never_reduces_the_reply_to_the_minimum(monkeypatch):
    """The question alone is above half of the refused size. That half is a guess, not a window."""
    messages, current = turns(12)
    messages[current]['content'] += ' some fact here' * 8000
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=262144)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='Earlier work.'))
    send, bodies = provider(request, store, models, 36000, max_tokens=8000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert [body['max_tokens'] for body in bodies] == [8000, ANY] and bodies[1]['max_tokens'] > 5000


def test_images_teach_no_size():
    """Their real cost is unknown, so the stated window only guides the resend."""
    state = {'last_sent': sent(tokens=56000, output=8192, size=64192, comparable=False)}
    v2.record_provider_rejection(state, {'limit': 32768, 'total': 40386})
    assert state['rejected_send']['known'] and state['rejected_send']['aim'] == 32768 * 95 // 100
    assert not state.get('observed_limits') and not state.get('stated_limits')
    assert state['output_caps'] == {'m': 32768 * 95 // 100 // 4}


@pytest.mark.asyncio
async def test_an_output_limit_that_is_never_sent_does_not_fill_the_learned_window(monkeypatch):
    store = MemoryStore(tool_loop(12), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0', window=131072)
    models['m']['info']['params'] = {'max_tokens': 20000}  # Known here, but this payload does not carry it.
    summarize = AsyncMock(return_value='Earlier work.')
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    send, bodies = provider(request, store, models, 14000, stated=True)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert state['last_sent']['size'] == v2.estimate_payload_tokens(bodies[-1]) and 'max_tokens' not in bodies[-1]
    for index in range(12, 15):
        store.messages['a0']['output'] += tool_output(index, f'RESULT-{index} ' + 'some fact here ' * 300)
        await run_with_context_retry(request, send)
        assert f'RESULT-{index} ' in json.dumps(bodies[-1])
    assert summarize.await_count == 1
    # Nothing was changed by a limit that is not in the request, so nothing is repeated.
    store = MemoryStore(*turns(1))
    request, _, models, _ = engine(monkeypatch, store, 'u0')
    models['m']['info']['params'] = {'max_tokens': 4000}
    send, bodies = provider(request, store, models, 1)
    assert is_context_limit_error(response_error(await run_with_context_retry(request, send))) and len(bodies) == 1


def test_a_summary_after_a_refusal_is_sized_for_the_real_window():
    settings, models = v2.CompactionSettings(mode='v2'), {'m': {'info': {'meta': {'context_window': 262144}}}}

    def output(**options):
        return v2.resolve_summary_budget(settings, 'm', models, {}, fixed_tokens=100, **options).output_reserve

    assert [output(), output(output_budget=2000)] == [13107, 2000]
    assert output(output_budget=2000, output_scale=4) == 8000  # A cut-off summary still gets more room.


@pytest.mark.asyncio
async def test_a_saved_summary_above_the_real_window_is_shortened(monkeypatch):
    """Nothing but the summary and the request is left, so only an excerpt of the summary can help."""
    messages, current = turns(20)
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=262144, recent_tokens=0)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(return_value='FACT ' + 'some fact here ' * 3000))
    await prepare(request, store, models, force=True)
    assert len(store.checkpoints) == 1
    send, bodies = provider(request, store, models, 6000)
    assert await run_with_context_retry(request, send) == {'choices': []}
    assert len(bodies) == 2 and 'FACT some fact here' in json.dumps(bodies[1])
    assert len(store.checkpoints) == 1


def test_the_lowered_reply_limit_changes_a_copy():
    payload = {'max_tokens': 9000, 'options': {'num_predict': 9000, 'num_ctx': 8192}, 'messages': []}
    original = copy.deepcopy(payload)
    assert v2.limit_output(payload, 700) == {
        **original,
        'max_tokens': 700,
        'options': {'num_predict': 700, 'num_ctx': 8192},
    }
    assert payload == original and v2.limit_output({'max_tokens': 500}, 700) == {'max_tokens': 500}
    assert v2.limit_output({'options': {'num_predict': -1}}, 700) == {'options': {'num_predict': -1}}
    # Anthropic accepts 1024 thinking tokens or more, and fewer than the reply limit.
    thinking = {'type': 'enabled', 'budget_tokens': 16000}
    for limit, expected in ((8000, (8000, 4000)), (300, (2048, 1024))):
        limited = v2.limit_output({'max_tokens': 32000, 'thinking': thinking}, limit)
        assert (limited['max_tokens'], limited['thinking']['budget_tokens']) == expected
    assert thinking['budget_tokens'] == 16000
    openrouter = v2.limit_output({'max_tokens': 32000, 'reasoning': {'max_tokens': 16000, 'effort': 'high'}}, 8000)
    assert openrouter == {'max_tokens': 8000, 'reasoning': {'max_tokens': 4000, 'effort': 'high'}}
    text = v2.limit_output({'max_tokens': '32000', 'reasoning': {'max_tokens': '4096'}}, 8000)
    assert text == {'max_tokens': 8000, 'reasoning': {'max_tokens': 4000}}


@pytest.mark.asyncio
async def test_what_a_refusal_taught_never_rejects_a_request_within_the_budget(monkeypatch):
    """The question alone is above the learned size, and the whole history is above B."""
    messages, current = turns(26)
    messages[current]['content'] += ' some fact here' * 3000
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current, window=20000)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=v2.CompactionFailure('Summary model failed')))
    v2.observe_limit(state, 'm', 9000)
    assert v2.estimate_payload_tokens(replay(store)) > 19000
    result = await prepare(request, store, models)
    assert 9000 < v2.estimate_payload_tokens(result) <= 19000 and 'could not be summarized' in json.dumps(result)


@pytest.mark.asyncio
async def test_one_message_above_the_budget_gets_a_useful_error(monkeypatch):
    messages, current = turns(5)
    messages[current]['content'] += ' some fact here' * 7000
    store = MemoryStore(messages, current)
    request, state, models, _ = engine(monkeypatch, store, current)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock())
    with pytest.raises(HTTPException, match='attach long text as a file') as caught:
        await prepare(request, store, models)
    assert caught.value.status_code == 400 and '19000' in caught.value.detail
    assert not v2.generate_summary.await_count and not state['last_sent']
    # A short message fits once the reply no longer takes the whole window.
    messages[current]['content'] = 'short'
    with pytest.raises(HTTPException, match=r'Lower the output limit \(max_tokens\), which reserves 19000 tokens'):
        await v2.prepare_v2_request(request, None, {**replay(store), 'max_tokens': 19000}, {}, 'm', models)


# --- when the summary model fails ----------------------------------------


@pytest.mark.asyncio
async def test_over_budget_reply_continues_with_excerpts_and_stops_asking(monkeypatch):
    messages, current = turns(20)
    store = MemoryStore(messages, current)
    request, state, models, events = engine(monkeypatch, store, current)
    summarize = AsyncMock(side_effect=v2.CompactionFailure('Summary model failed'))
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    raw = copy.deepcopy(store.messages)
    for _ in range(3):
        result = await prepare(request, store, models)
        assert v2.estimate_payload_tokens(result) <= v2.resolve_budget(state['settings'], 'm', models, {}).input_budget
        text = json.dumps(result)
        assert 'QUESTION-0' in text and 'QUESTION-19' in text and 'could not be summarized' in text
    # The same size in the same reply does not wait for the failed model again, or repeat the notice.
    assert summarize.await_count == 1
    assert len([d for _, d in events if d.get('error')]) == 1
    assert store.messages == raw and not store.checkpoints and not state['last_compacted']
    # A new reply tries again.
    request, _, _, _ = engine(monkeypatch, store, current)
    summarize.side_effect, summarize.return_value = None, 'Earlier work.'
    await prepare(request, store, models)
    assert len(store.checkpoints) == 1


@pytest.mark.asyncio
async def test_excerpts_do_not_depend_on_the_summary_allowance(monkeypatch):
    messages, current = turns(8, words=200)
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, window=4096, summary_output_percent=1)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=v2.CompactionFailure('Summary model failed')))
    assert 'could not be summarized' in json.dumps(await prepare(request, store, models))


@pytest.mark.asyncio
async def test_manual_compaction_never_uses_excerpts(monkeypatch):
    messages, current = turns(20)
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current)
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=v2.CompactionFailure('Summary model failed')))
    with pytest.raises(HTTPException) as error:
        await prepare(request, store, models, force=True, admit_tools=False)
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_failed_compaction_waits_for_growth_while_the_request_fits(monkeypatch):
    messages, current = turns(12)
    store = MemoryStore(messages, current)
    size = v2.estimate_payload_tokens(replay(store))
    request, state, models, _ = engine(monkeypatch, store, current, window=size * 100 // 92)
    summarize = AsyncMock(side_effect=v2.CompactionFailure('Summary model failed'))
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    for _ in range(3):
        assert await prepare(request, store, models) == replay(store)
    assert summarize.await_count == 1
    assert state['compaction_backoff']['m']['retry_at'] > size
    await prepare(request, store, models, force=True)
    assert summarize.await_count == 2


@pytest.mark.asyncio
async def test_same_prompt_has_separate_calibration_and_summary_backoff_for_each_model(monkeypatch):
    messages, current = turns(12)
    store = MemoryStore(messages, current)
    size = v2.estimate_payload_tokens(replay(store))
    request, state, models, _ = engine(monkeypatch, store, current, window=size * 100 // 92)
    models['other'] = {**models['m'], 'id': 'other'}
    summarize = AsyncMock(side_effect=v2.CompactionFailure('summary unavailable'))
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    await prepare(request, store, models)
    v2.record_provider_usage(state, {'input_tokens': size - 100})
    # The provider payload can use the same upstream alias for both server models.
    await v2.prepare_v2_request(request, None, replay(store), {}, 'other', models)
    assert summarize.await_count == 2 and state['last_usage']['tokens'] == size
    v2.record_provider_usage(state, {'input_tokens': size - 200})
    assert v2.request_tokens(replay(store), state, 'm') == (size - 100, 'provider:single-call')
    assert v2.request_tokens(replay(store), state, 'other') == (size - 200, 'provider:single-call')
    await prepare(request, store, models)
    assert summarize.await_count == 2


@pytest.mark.asyncio
async def test_a_request_that_stops_fitting_gets_its_own_attempt(monkeypatch):
    """Failures while the request still fits must not lead to excerpts later without asking again."""
    store = MemoryStore(tool_loop(73), 'a0')
    request, state, models, events = engine(monkeypatch, store, 'u0', window=100000, recent_tokens=20000)
    summarize = AsyncMock(side_effect=v2.CompactionFailure('Summary request timed out'))
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    limit = v2.resolve_budget(state['settings'], 'm', models, {}).input_budget
    rounds = 73
    while v2.estimate_payload_tokens(replay(store)) <= limit:
        assert await prepare(request, store, models) == replay(store)
        store.messages['a0']['output'] += tool_output(rounds, f'RESULT-{rounds} ' + 'some fact here ' * 400)
        rounds += 1
    failed = summarize.await_count
    assert failed >= 2 and state['compaction_backoff']['m']['retry_at'] <= limit
    summarize.side_effect, summarize.return_value = None, 'Earlier work.'
    result = await prepare(request, store, models)
    assert summarize.await_count == failed + 1 and v2.history_message('Earlier work.') in result['messages']


@pytest.mark.asyncio
async def test_provider_refusal_below_input_budget_does_not_suppress_first_crossing(monkeypatch):
    store = MemoryStore(tool_loop(6, words=1000), 'a0')
    request, state, models, _ = engine(monkeypatch, store, 'u0', window=20000, trigger_percent=95)
    summary = AsyncMock(side_effect=[v2.CompactionFailure('outage'), 'Recovered'])
    monkeypatch.setattr(v2, 'generate_summary', summary)
    size = v2.estimate_payload_tokens(replay(store))
    store.messages['a0']['output'][1]['output'][0]['text'] += ' hello' * (18950 - size)
    send, bodies = provider(request, store, models, 18900)
    await run_with_context_retry(request, send)
    assert summary.await_count == 1 and v2.estimate_payload_tokens(replay(store)) <= 19000
    assert 'incomplete excerpts' in str(bodies[-1])
    store.messages['a0']['output'] += tool_output(6, 'new ' * 130)
    assert v2.estimate_payload_tokens(replay(store)) > 19000
    await run_with_context_retry(request, send)
    assert summary.await_count == 2 and v2.history_message('Recovered') in bodies[-1]['messages']


@pytest.mark.asyncio
async def test_source_too_small_to_summarize_covers_more_history(monkeypatch):
    messages, current = turns(18)
    store = MemoryStore(messages, current)
    request, _, models, _ = engine(monkeypatch, store, current, recent_tokens=9000)
    summarize = AsyncMock(side_effect=[v2.SummaryNotReducedError('did not reduce'), 'Earlier work.'])
    monkeypatch.setattr(v2, 'generate_summary', summarize)
    await prepare(request, store, models)
    first, second = (call.args[4] for call in summarize.await_args_list)
    assert len(second) > len(first) and len(store.checkpoints) == 1


# --- two replies of one model compact together ---------------------------


@pytest.mark.asyncio
async def test_checkpoint_committed_after_listing_cannot_be_superseded_by_stale_plan(monkeypatch):
    messages, current = turns(18)
    store = MemoryStore(messages, current)
    later, _, models, _ = engine(monkeypatch, store, current)
    earlier, _, _, _ = engine(monkeypatch, store, current, recent_tokens=0)
    original = store.list_checkpoints
    monkeypatch.setattr(v2, 'generate_summary', AsyncMock(side_effect=['winner', 'stale']))

    async def interleave(*args):
        snapshot = await original(*args)
        monkeypatch.setattr(store, 'list_checkpoints', original)
        await prepare(earlier, store, models)
        return snapshot

    monkeypatch.setattr(store, 'list_checkpoints', interleave)
    result = await prepare(later, store, models)
    assert v2.history_message('winner') in result['messages']
    assert len(store.checkpoints) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('edited', [False, True])
async def test_losing_reply_adopts_the_winning_checkpoint_of_unchanged_history(monkeypatch, edited):
    messages, current = turns(18)
    store = MemoryStore(messages, current)
    request, _, models, events = engine(monkeypatch, store, current)
    other, _, _, _ = engine(monkeypatch, store, current)
    calls = 0

    async def summarize(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:  # The other reply finishes first.
            await prepare(other, store, models)
            if edited:
                store.messages['a0']['content'] = 'edited answer'
        return f'Summary {calls}'

    monkeypatch.setattr(v2, 'generate_summary', summarize)
    if edited:
        # The summary describes text that no longer exists; it must not be adopted.
        with pytest.raises(HTTPException) as error:
            await prepare(request, store, models)
        assert error.value.status_code == 400 and len(store.checkpoints) == 1
        return
    result = await prepare(request, store, models)
    assert calls == 2 and len(store.checkpoints) == 1
    assert v2.history_message('Summary 2') in result['messages']


# --- summary calls -------------------------------------------------------


def summary_budget(window=20000, **options):
    settings = v2.CompactionSettings(**options)
    models = {'m': {'info': {'meta': {'context_window': window}}}}
    return settings, lambda fixed, scale=1: v2.resolve_summary_budget(
        settings, 'm', models, {}, fixed_tokens=fixed, output_scale=scale
    )


SOURCE = [{'role': 'user', 'content': 'some fact here ' * 6000}]


@pytest.fixture
def no_pause(monkeypatch):
    pause = AsyncMock()
    monkeypatch.setattr(v2.asyncio, 'sleep', pause)
    return pause


@pytest.mark.asyncio
async def test_truncated_summary_is_retried_with_more_room_and_a_lower_target(no_pause):
    settings, budget_for = summary_budget()
    bodies = []

    async def provider(body):
        bodies.append(copy.deepcopy(body))
        stop = 'length' if len(bodies) == 1 else 'stop'
        return {'choices': [{'message': {'content': 'part of a handoff'}, 'finish_reason': stop}]}

    result = await v2.progressive_summary(SOURCE, '', settings, {'messages': []}, 0, provider, budget_for=budget_for)
    assert result == 'part of a handoff'
    assert bodies[1]['max_tokens'] == 4 * bodies[0]['max_tokens'] == 4000
    targets = [body['messages'][0]['content'].rsplit('\n', 1)[1] for body in bodies]
    assert targets[:2] == ['Write at most about 500 tokens.', 'Write at most about 250 tokens.']
    no_pause.assert_not_awaited()


@pytest.mark.asyncio
async def test_refused_larger_summary_output_returns_to_the_accepted_one(no_pause):
    settings, budget_for = summary_budget()
    caps = []

    async def provider(body):
        caps.append(body['max_tokens'])
        if caps[-1] > 1000:
            raise HTTPException(400, 'max_tokens is too large: this model supports at most 1000 completion tokens')
        stop = 'length' if len(caps) == 1 else 'stop'
        return {'choices': [{'message': {'content': 'handoff'}, 'finish_reason': stop}]}

    source = [{'role': 'user', 'content': 'some fact here ' * 100}]
    result = await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, budget_for=budget_for)
    assert result == 'handoff' and caps == [1000, 4000, 1000]


@pytest.mark.asyncio
@pytest.mark.parametrize('real,cut', [(8192, False), (12000, False), (32768, True)])
async def test_summary_output_allowance_shrinks_with_an_overstated_window(no_pause, real, cut):
    """The provider counts input plus reserved output against a much smaller real window."""
    settings, budget_for = summary_budget(262144)
    sent, observed = [], []

    async def provider(body):
        size = v2.estimate_payload_tokens(body) + body['max_tokens']
        sent.append(size)
        if size > real:
            raise HTTPException(400, f"This model's maximum context length is {real} tokens")
        stop = 'length' if cut and len(observed) == 0 else 'stop'
        return {'choices': [{'message': {'content': 'handoff'}, 'finish_reason': stop}]}

    source = [{'role': 'user', 'content': 'some fact here ' * 4000}]
    options = {'budget_for': budget_for, 'on_overflow': lambda body, size: observed.append(size)}
    assert await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, **options) == 'handoff'
    assert len(observed) <= 4 and len(sent) <= 14
    # A later summary of the same reply does not reserve the refused amount again.
    refused, before = min(observed), len(observed)
    sent.clear()
    await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, observed_limit=refused, **options)
    assert len(observed) - before <= 1 and max(sent) < refused


@pytest.mark.asyncio
async def test_a_summary_that_stays_truncated_is_never_accepted(no_pause):
    settings, budget_for = summary_budget()
    cut = {'choices': [{'message': {'content': '', 'reasoning_content': 'hm'}, 'finish_reason': 'length'}]}
    provider = AsyncMock(return_value=cut)
    with pytest.raises(v2.SummaryTruncatedError):
        await v2.progressive_summary(SOURCE, '', settings, {'messages': []}, 0, provider, budget_for=budget_for)
    assert provider.await_count == 2


@pytest.mark.asyncio
async def test_tool_summaries_keep_their_instruction_and_strict_allowance(no_pause):
    settings, budget_for = summary_budget()
    provider = AsyncMock(return_value={'choices': [{'message': {'content': 'word ' * 1200}}]})
    with pytest.raises(v2.CompactionFailure, match='output allowance'):
        await v2.progressive_summary(
            SOURCE, '', settings, {'messages': []}, 0, provider, budget_for=budget_for, purpose='tool'
        )
    assert provider.await_args.args[0]['messages'][0]['content'] == v2.DEFAULT_SUMMARY_PROMPT


@pytest.mark.asyncio
async def test_summary_overflow_shrinks_past_the_retry_limit_and_is_remembered(no_pause):
    settings, budget_for = summary_budget(200000)
    settings = settings.model_copy(update={'max_retries': 0})
    source = [{'role': 'user', 'content': 'some fact here ' * 40000}]
    limit, sizes, observed = 30000, [], []

    async def provider(body):
        sizes.append(v2.estimate_payload_tokens(body))
        if sizes[-1] + body['max_tokens'] > limit:
            raise HTTPException(400, 'The input token count exceeds the maximum number of tokens allowed')
        return {'choices': [{'message': {'content': 'handoff'}}]}

    options = {'budget_for': budget_for, 'on_overflow': lambda body, size: observed.append(size)}
    await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, **options)
    rejected = [size for size in sizes if size + 10000 > limit]
    assert len(rejected) == 3 and sizes[:3] == rejected and len(observed) == 3
    # The next summary of this reply starts below what was refused.
    refused = min(observed)
    sizes.clear()
    await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, observed_limit=refused, **options)
    assert sizes[0] + 10000 < refused
    no_pause.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failed', [3, 5, 8])
async def test_an_outage_after_the_larger_output_was_answered_keeps_it(no_pause, failed):
    settings, budget_for = summary_budget(32768)
    caps = []

    async def provider(body):
        caps.append(body['max_tokens'])
        if len(caps) == failed:
            return {'error': {'message': 'overloaded', 'code': 503}}
        stop = 'length' if caps[-1] < 4000 else 'stop'  # Reasoning needs more than the first allowance.
        return {'choices': [{'message': {'content': 'handoff'}, 'finish_reason': stop}]}

    source = [{'role': 'user', 'content': 'some fact here ' * 50000}]
    result = await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, budget_for=budget_for)
    assert result == 'handoff' and len(caps) > 8 and set(caps[1:]) == {4 * caps[0]}


@pytest.mark.asyncio
async def test_a_still_larger_output_can_be_refused_after_a_smaller_one_was_answered(no_pause):
    """The larger cap grows when the first summary replaces a long handoff."""
    settings, budget_for = summary_budget(16000, summary_output_percent=12)
    caps = []

    async def provider(body):
        caps.append(body['max_tokens'])
        if caps[-1] > 4300:
            raise HTTPException(400, 'max_tokens is too large: this model supports at most 4300 completion tokens')
        stop = 'length' if len(caps) == 1 else 'stop'
        return {'choices': [{'message': {'content': 'handoff'}, 'finish_reason': stop}]}

    source, handoff = [{'role': 'user', 'content': 'some fact here ' * 4000}], 'some fact here ' * 1000
    result = await v2.progressive_summary(
        source, handoff, settings, {'messages': []}, 0, provider, budget_for=budget_for
    )
    assert result == 'handoff' and caps[0] < caps[1] <= 4300 < caps[2] and set(caps[3:]) == {caps[0]}


@pytest.mark.asyncio
async def test_a_long_handoff_does_not_split_the_source_into_tiny_fragments(no_pause):
    settings, budget_for = summary_budget(262144)
    calls = []

    async def provider(body):
        calls.append(body)
        return {'choices': [{'message': {'content': 'handoff'}}]}

    source, handoff = [{'role': 'user', 'content': 'some fact here ' * 4000}], 'some fact here ' * 3000
    options = {'budget_for': budget_for, 'observed_limit': 12000}
    await v2.progressive_summary(source, handoff, settings, {'messages': []}, 0, provider, **options)
    assert 2 <= len(calls) <= 12


@pytest.mark.asyncio
async def test_a_refusal_by_the_local_guard_teaches_no_provider_limit(no_pause):
    """Native framing can make a fragment larger than planned. Nothing was sent or refused then."""
    settings, budget_for = summary_budget(200000)
    observed, sizes = [], []

    async def provider(body):
        sizes.append(v2.estimate_payload_tokens(body))
        if len(sizes) == 1:
            raise v2.SummaryBudgetError('Internal summary input tokens exceed the effective model context')
        return {'choices': [{'message': {'content': 'handoff'}}]}

    source = [{'role': 'user', 'content': 'some fact here ' * 40000}]
    options = {'budget_for': budget_for, 'on_overflow': lambda body, size: observed.append(size)}
    await v2.progressive_summary(source, '', settings, {'messages': []}, 0, provider, **options)
    assert not observed and sizes[1] < sizes[0] * 0.6
    models = {'m': {'info': {'meta': {'context_window': 4096}}}}
    guard = v2.SummaryRequestGuard(settings, 'm', models, {}, 100, 'max_tokens', 10, 200000)
    with pytest.raises(v2.SummaryBudgetError):
        await guard.enforce({'model': 'm', 'messages': source, 'max_tokens': 100}, 'm')


@pytest.mark.asyncio
async def test_a_cut_off_tool_summary_is_retried_with_more_room(no_pause):
    settings, budget_for = summary_budget()
    bodies = []

    async def provider(body):
        bodies.append(copy.deepcopy(body))
        stop = 'length' if len(bodies) == 1 else 'stop'
        return {'choices': [{'message': {'content': 'part of a result'}, 'finish_reason': stop}]}

    options = {'budget_for': budget_for, 'purpose': 'tool'}
    await v2.progressive_summary(SOURCE, '', settings, {'messages': []}, 0, provider, **options)
    first, second = (body['messages'][0]['content'] for body in bodies[:2])
    assert first == v2.DEFAULT_SUMMARY_PROMPT and second.endswith('Write at most about 250 tokens.')
    assert bodies[1]['max_tokens'] == 4 * bodies[0]['max_tokens']


@pytest.mark.asyncio
async def test_provider_outage_is_retried_after_a_pause(no_pause):
    settings, budget_for = summary_budget()
    provider = AsyncMock(
        side_effect=[HTTPException(503, 'overloaded'), {'choices': [{'message': {'content': 'handoff'}}]}] * 9
    )
    assert await v2.progressive_summary(
        [{'role': 'user', 'content': 'some fact here ' * 100}],
        '',
        settings,
        {'messages': []},
        0,
        provider,
        budget_for=budget_for,
    )
    no_pause.assert_awaited_once()
    assert asyncio.sleep is no_pause
