import json

import pytest

from open_webui.utils.native_providers import make_binding, normalize_response, stream_response

pytestmark = pytest.mark.asyncio

ANTHROPIC_CALL = {'type': 'tool_use', 'name': 'lookup', 'id': 'call_1', 'input': {}}
GEMINI_CALL = {'functionCall': {'name': 'lookup', 'args': {}}}


def binding(kind):
    return make_binding(kind, 'https://provider.example/v1', 'model')


async def chunks(events, *, expect_early_stop=False):
    for event in events:
        yield f'data: {json.dumps(event)}\n\n'.encode()
    if expect_early_stop:
        pytest.fail('Read past Anthropic message_stop')


def reply(kind, block, reason):
    if kind == 'gemini':
        start = {'index': 0, 'content': {'parts': [block]}}
        finish = {'index': 0, 'finishReason': reason}
        return {'candidates': [{**start, **finish}]}, [{'candidates': [start]}, {'candidates': [finish]}]
    return {'content': [block], 'stop_reason': reason}, [
        {'type': 'message_start', 'message': {'id': 'msg_1'}},
        {'type': 'content_block_start', 'index': 0, 'content_block': block},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': reason}},
        {'type': 'message_stop'},
    ]


async def assert_rejected(kind, events):
    emitted = []
    with pytest.raises(ValueError):
        async for frame in stream_response(kind, chunks(events), 'model', binding(kind)):
            emitted.append(frame)
    for frame in emitted:
        assert b'[DONE]' not in frame
        assert not json.loads(frame.removeprefix(b'data: '))['choices'][0]['delta'].get('tool_calls')


@pytest.mark.parametrize(
    'kind,reason',
    [
        ('anthropic', 'end_turn'),
        ('anthropic', 'refusal'),
        ('anthropic', 'max_tokens'),
        ('anthropic', 'model_context_window_exceeded'),
        ('anthropic', 'schema_enforcement_failed'),
        ('gemini', 'SAFETY'),
        ('gemini', 'MAX_TOKENS'),
        ('gemini', 'CONTINUATION'),
        ('gemini', 'OTHER'),
        ('gemini', 'MISSING_THOUGHT_SIGNATURE'),
    ],
)
async def test_non_tool_stop_never_releases_calls(kind, reason):
    data, events = reply(kind, ANTHROPIC_CALL if kind == 'anthropic' else GEMINI_CALL, reason)
    await assert_rejected(kind, events)
    with pytest.raises(ValueError):
        normalize_response(kind, data, 'model', binding(kind))


@pytest.mark.parametrize('kind', ['anthropic', 'gemini'])
async def test_call_without_stop_reason_is_incomplete(kind):
    data, events = reply(kind, ANTHROPIC_CALL if kind == 'anthropic' else GEMINI_CALL, None)
    await assert_rejected(kind, events)
    with pytest.raises(ValueError):
        normalize_response(kind, data, 'model', binding(kind))


@pytest.mark.parametrize(
    'kind,invalid',
    [
        ('gemini', {'candidates': [None]}),
        ('gemini', {'candidates': [{'content': None}]}),
        ('gemini', {'promptFeedback': []}),
        ('anthropic', {'type': 'message_start', 'message': None}),
        ('anthropic', {'type': 'message_delta', 'delta': None}),
        ('anthropic', {'type': 'message_delta', 'delta': {}, 'usage': ['unknown']}),
    ],
)
async def test_malformed_envelopes_are_provider_errors(kind, invalid):
    await assert_rejected(kind, [invalid])
    with pytest.raises(ValueError):
        normalize_response(kind, invalid, 'model', binding(kind))


@pytest.mark.parametrize('fragment', [None, False, {}, 0, ['{}']])
async def test_anthropic_rejects_non_string_tool_fragments(fragment):
    _, events = reply('anthropic', ANTHROPIC_CALL, 'tool_use')
    delta = {'type': 'input_json_delta', 'partial_json': fragment}
    events.insert(2, {'type': 'content_block_delta', 'index': 0, 'delta': delta})
    await assert_rejected('anthropic', events)


@pytest.mark.parametrize('value', [True, ' ', ['invalid']])
async def test_malformed_signatures_cannot_release_calls(value):
    _, events = reply('gemini', {**GEMINI_CALL, 'thoughtSignature': value}, 'STOP')
    await assert_rejected('gemini', events)
    for block in [
        {'type': 'thinking', 'thinking': '', 'signature': value},
        {'type': 'redacted_thinking', 'data': value},
    ]:
        _, events = reply('anthropic', block, 'tool_use')
        events[3:3] = [
            {'type': 'content_block_start', 'index': 1, 'content_block': ANTHROPIC_CALL},
            {'type': 'content_block_stop', 'index': 1},
        ]
        await assert_rejected('anthropic', events)


@pytest.mark.parametrize(
    'kind,reason',
    [
        ('anthropic', 'schema_enforcement_failed'),
        ('gemini', 'MISSING_THOUGHT_SIGNATURE'),
        ('gemini', 'TOO_MANY_TOOL_CALLS'),
        ('gemini', 'MALFORMED_RESPONSE'),
    ],
)
async def test_provider_failure_with_text_is_not_a_successful_stop(kind, reason):
    block = {'type': 'text', 'text': 'partial'} if kind == 'anthropic' else {'text': 'partial'}
    data, events = reply(kind, block, reason)
    await assert_rejected(kind, events)
    with pytest.raises(ValueError):
        normalize_response(kind, data, 'model', binding(kind))


@pytest.mark.parametrize('kind,reason', [('anthropic', 'model_context_window_exceeded'), ('gemini', 'CONTINUATION')])
async def test_partial_text_has_length_finish_reason(kind, reason):
    block = {'type': 'text', 'text': 'partial'} if kind == 'anthropic' else {'text': 'partial'}
    data, events = reply(kind, block, reason)
    choice = normalize_response(kind, data, 'model', binding(kind))['choices'][0]
    assert choice['message']['content'] == 'partial'
    assert choice['finish_reason'] == 'length'
    frames = [frame async for frame in stream_response(kind, chunks(events), 'model', binding(kind))]
    assert frames[-1] == b'data: [DONE]\n\n'
    assert json.loads(frames[-2].removeprefix(b'data: '))['choices'][0]['finish_reason'] == 'length'


@pytest.mark.parametrize('change_index', [True, False])
async def test_gemini_stream_cannot_combine_different_candidates(change_index):
    _, events = reply('gemini', GEMINI_CALL, 'STOP')
    if change_index:
        events[-1]['candidates'][0]['index'] = 1
    else:
        events += [{'candidates': [{'index': 0, 'content': {'parts': [{'text': 'second'}]}, 'finishReason': 'STOP'}]}]
    await assert_rejected('gemini', events)


@pytest.mark.parametrize('invalid', [{'name': ' '}, {'id': ''}, {'id': 42}, {'input': []}, {'input': None}])
async def test_anthropic_rejects_malformed_calls(invalid):
    data, events = reply('anthropic', {**ANTHROPIC_CALL, **invalid}, 'tool_use')
    await assert_rejected('anthropic', events)
    with pytest.raises(ValueError):
        normalize_response('anthropic', data, 'model', binding('anthropic'))


@pytest.mark.parametrize(
    'replacement',
    [
        [],
        [{'type': 'content_block_stop', 'index': 1}],
        [
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'wrong type'}},
            {'type': 'content_block_stop', 'index': 0},
        ],
        [{'type': 'content_block_stop', 'index': 0}, {'type': 'content_block_stop', 'index': 0}],
    ],
    ids=['open', 'wrong-index', 'wrong-delta', 'duplicate-stop'],
)
async def test_anthropic_invalid_block_sequence(replacement):
    _, events = reply('anthropic', ANTHROPIC_CALL, 'tool_use')
    events[2:3] = replacement
    await assert_rejected('anthropic', events)


async def test_anthropic_incomplete_second_call_withholds_entire_batch():
    _, events = reply('anthropic', ANTHROPIC_CALL, 'tool_use')
    events[3:3] = [
        {'type': 'content_block_start', 'index': 1, 'content_block': {**ANTHROPIC_CALL, 'id': 'call_2'}},
        {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"x":'}},
    ]
    await assert_rejected('anthropic', events)


async def test_anthropic_uses_latest_signature_and_finishes_at_message_stop():
    _, events = reply('anthropic', {'type': 'thinking', 'thinking': ''}, 'end_turn')
    events[2:2] = [
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': signature}}
        for signature in ['first', 'latest']
    ]
    events.insert(1, {'type': 'future_metadata'})
    stream = stream_response('anthropic', chunks(events, expect_early_stop=True), 'model', binding('anthropic'))
    frames = [frame async for frame in stream]
    assert frames[-1] == b'data: [DONE]\n\n'
    deltas = [json.loads(frame.removeprefix(b'data: '))['choices'][0]['delta'] for frame in frames[:-1]]
    details = next(delta['reasoning_details'] for delta in deltas if 'reasoning_details' in delta)
    assert details[0]['data']['blocks'][0]['signature'] == 'latest'


@pytest.mark.parametrize('kind', ['anthropic', 'gemini'])
async def test_stream_usage_snapshots_match_nonstream_without_double_counting(kind):
    expected = {
        'prompt_tokens': 13,
        'completion_tokens': 5,
        'total_tokens': 18,
        'prompt_tokens_details': {'cached_tokens': 0},
        'completion_tokens_details': {'reasoning_tokens': 2},
    }
    if kind == 'gemini':
        data, events = reply(kind, {'text': 'ok'}, 'STOP')
        first = {'promptTokenCount': 10, 'cachedContentTokenCount': 0, 'candidatesTokenCount': 1}
        last = {'toolUsePromptTokenCount': 3, 'thoughtsTokenCount': 2, 'candidatesTokenCount': 3}
        events[0]['usageMetadata'] = first
        events.append({'usageMetadata': last})
        data['usageMetadata'] = {**first, **last}
    else:
        data, events = reply(kind, {'type': 'text', 'text': 'ok'}, 'end_turn')
        first = {'input_tokens': 10, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 3, 'output_tokens': 1}
        last = {'output_tokens': 5, 'output_tokens_details': {'thinking_tokens': 2}}
        events[0]['message']['usage'] = first
        events[-2]['usage'] = {**last, 'input_tokens': None, 'cache_read_input_tokens': None}
        data['usage'] = {**first, **last}
        expected['cache_creation_input_tokens'] = 3
    assert normalize_response(kind, data, 'model', binding(kind))['usage'] == expected
    frames = [frame async for frame in stream_response(kind, chunks(events), 'model', binding(kind))]
    assert json.loads(frames[-2].removeprefix(b'data: '))['usage'] == expected
