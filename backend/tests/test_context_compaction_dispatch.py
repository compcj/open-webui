import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from open_webui.utils.context_compaction_dispatch import is_context_limit_error, run_with_context_retry, stated_limit


def request(mode='v2'):
    return SimpleNamespace(state=SimpleNamespace(context_compaction={'mode': mode}))


@pytest.mark.asyncio
async def test_http_context_limit_retries_once_with_force_without_tools():
    req = request()
    forced = []

    async def send():
        forced.append(req.state.context_compaction.get('force', False))
        if len(forced) == 1:
            return JSONResponse({'error': {'code': 'context_length_exceeded'}}, status_code=400)
        return {'choices': [{'message': {'content': 'ok'}}]}

    result = await run_with_context_retry(req, send)
    assert result['choices'][0]['message']['content'] == 'ok'
    assert forced == [False, True]
    assert not req.state.context_compaction.get('force')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'mode,error',
    [('off', 'context_length_exceeded'), ('legacy', 'context_length_exceeded'), ('v2', 'rate_limit_exceeded')],
)
async def test_only_v2_explicit_context_errors_retry(mode, error):
    send = AsyncMock(return_value=JSONResponse({'error': {'code': error}}, status_code=400))
    await run_with_context_retry(request(mode), send)
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_failed_response_with_completed_hosted_work_is_not_retried():
    body = {
        'output': [{'type': 'web_search_call', 'status': 'completed'}],
        'error': {'code': 'context_length_exceeded'},
    }
    for response in (body, JSONResponse(body, 400)):
        send = AsyncMock(return_value=response)
        assert await run_with_context_retry(request(), send) is response
        send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [429, 'rate_limit_exceeded', 'invalid_parameter'])
async def test_gateway_echo_cannot_trigger_recovery(code):
    raw = {
        'error': {'code': code, 'message': 'Request rejected'},
        'instructions': 'maximum context length is 2048 tokens',
        'tools': [{'description': 'Your messages resulted in 3000 tokens.'}],
    }
    wrapped = {'error': {'message': 'Provider returned error', 'metadata': {'raw': json.dumps(raw)}}}
    assert not is_context_limit_error(wrapped)
    assert stated_limit(wrapped) == {}
    failure = JSONResponse(wrapped, status_code=400)
    send = AsyncMock(return_value=failure)
    assert await run_with_context_retry(request(), send) is failure
    send.assert_awaited_once()


@pytest.mark.parametrize('metadata', ['maximum context length is 2048', {'message': 'prompt too long: 9000 tokens'}])
def test_only_gateway_raw_can_report_an_error_from_metadata(metadata):
    wrapped = {'error': {'metadata': metadata, 'message': 'Provider failed'}}
    assert not is_context_limit_error(wrapped)
    assert stated_limit(wrapped) == {}


def test_gateway_uses_inner_provider_error_for_both_detection_and_counts():
    raw = {
        'response': {
            'instructions': 'maximum context length is 2048 tokens',
            'error': {'code': 'exceed_context_size_error', 'n_ctx': 8192, 'n_prompt_tokens': 9200},
        },
    }
    wrapped = {'error': {'metadata': {'message': 'maximum context length is 2048', 'raw': f'data: {json.dumps(raw)}'}}}
    assert is_context_limit_error(wrapped)
    assert stated_limit(wrapped) == {'limit': 8192, 'input': 9200}


@pytest.mark.asyncio
async def test_direct_stream_recovery_uses_structured_rpc_error_and_closes_both_queues(monkeypatch):
    import logging
    import uuid

    from test_context_compaction_recovery import MemoryStore, engine, read, replay, turns
    from test_web_tool_citations import load_functions

    store = MemoryStore(*turns(1))
    req, state, models, _ = engine(monkeypatch, store, 'u0')
    queues, limits = {}, []

    async def browser(event):
        data = event['data']
        limits.append(data['form_data']['max_tokens'])
        if len(limits) == 1:
            return {
                'instructions': 'Maximum context length is 2048 tokens.',
                'error': {'message': 'Maximum context length is 3000 tokens. Your messages resulted in 100 tokens.'},
            }
        await queues[data['channel']].put({'choices': [{'delta': {'content': 'ok'}}]})
        await queues[data['channel']].put({'done': True})
        return {'status': True}

    namespace = dict(
        log=logging.getLogger(__name__),
        logging=logging,
        uuid=uuid,
        asyncio=asyncio,
        EVENT_QUEUES=queues,
        StreamingResponse=StreamingResponse,
        get_event_call=AsyncMock(return_value=browser),
    )
    load_functions(namespace, 'utils/chat.py', {'generate_direct_chat_completion'})

    async def send():
        payload = {**replay(store), 'max_tokens': 4000, 'stream': True}
        return await namespace['generate_direct_chat_completion'](req, payload, None, models)

    assert '"ok"' in await read(await run_with_context_retry(req, send))
    assert len(limits) == 2 and limits[0] == 4000 and limits[1] < 3000
    assert state['stated_limits']['m'] > 2048 and not queues


@pytest.mark.asyncio
async def test_deferred_streams_keep_their_own_provider_limits_and_resends(monkeypatch):
    from open_webui.utils import context_compaction_v2 as v2
    from test_context_compaction_recovery import MemoryStore, engine, read, replay, stream, turns

    store = MemoryStore(*turns(1))
    req, state, models, _ = engine(monkeypatch, store, 'u0')
    models['n'] = {**models['m'], 'id': 'n'}
    limits = {'m': [], 'n': []}

    async def start(model, window):
        async def send():
            payload = {**replay(store), 'model': model, 'max_tokens': 4000}
            body = await v2.prepare_v2_request(req, None, payload, {}, model, models, force=bool(state.get('force')))
            limits[model].append(body['max_tokens'])
            if len(limits[model]) == 1:
                message = f'Maximum context length is {window} tokens. Your messages resulted in 100 tokens.'
                return stream('data: ' + json.dumps({'error': {'message': message}}) + '\n\n')
            return stream('data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

        return await run_with_context_retry(req, send)

    first, second = await start('m', 2000), await start('n', 3000)
    assert '"ok"' in await read(first)
    assert set(state['observed_limits']) == set(state['stated_limits']) == {'m'}
    assert '"ok"' in await read(second)
    assert state['stated_limits']['m'] < state['stated_limits']['n']
    assert all(len(values) == 2 and values[0] == 4000 > values[1] for values in limits.values())


@pytest.mark.asyncio
async def test_http_rate_limit_takes_precedence_over_overflow_wording():
    detail = 'Too many requests. Reduce your maximum context length.'
    send = AsyncMock(return_value=JSONResponse({'message': detail}, status_code=429))
    assert (await run_with_context_retry(request(), send)).status_code == 429
    send.assert_awaited_once()
    send = AsyncMock(side_effect=HTTPException(429, detail))
    with pytest.raises(HTTPException, match='Too many requests'):
        await run_with_context_retry(request(), send)
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_request_that_was_not_prepared_here_is_resent_once():
    send = AsyncMock(return_value=JSONResponse({'error': {'code': 'context_length_exceeded'}}, status_code=400))
    await run_with_context_retry(request(), send)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_streaming_context_error_before_content_retries_and_closes_responses():
    cleanup = AsyncMock()

    async def failed():
        yield 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        yield 'data: {"error":{"code":"context_length_'
        yield 'exceeded"}}\n\n'

    async def success():
        yield 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'

    send = AsyncMock(
        side_effect=[StreamingResponse(failed(), background=BackgroundTask(cleanup)), StreamingResponse(success())]
    )
    response = await run_with_context_retry(request(), send)
    output = ''.join([str(x) async for x in response.body_iterator])
    assert 'ok' in output and 'context_length' not in output
    assert send.await_count == 2
    cleanup.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_retry_after_content_or_tool_delta_is_delivered():
    for delta in ('{"content":"already visible"}', '{"tool_calls":[{"id":"call_1"}]}'):

        async def stream():
            yield f'data: {{"choices":[{{"delta":{delta}}}]}}\n\n'
            yield 'data: {"error":{"code":"context_length_exceeded"}}\n\n'

        send = AsyncMock(return_value=StreamingResponse(stream()))
        response = await run_with_context_retry(request(), send)
        assert len([x async for x in response.body_iterator]) == 2
        assert send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'event',
    [
        {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'id': 'call-1'}},
        {'type': 'response.output_item.done', 'item': {'type': 'web_search_call', 'status': 'completed'}},
        {'type': 'response.web_search_call.in_progress', 'item_id': 'search-1'},
        {'type': 'response.output_text.done', 'text': 'already written'},
        {'type': 'vendor.hosted_tool.done', 'status': 'completed'},
        {'type': 'response.web_search_call.failed', 'error': {'code': 'context_length_exceeded'}},
        {'type': 'response.in_progress', 'response': {'output': [{'type': 'message'}]}},
    ],
)
async def test_responses_output_prevents_context_retry_even_without_a_delta(event):
    failure = {'type': 'response.failed', 'response': {'error': {'code': 'context_length_exceeded'}}}
    chunks = [f'data: {json.dumps(item)}\n\n' for item in (event, failure)]

    async def stream():
        for chunk in chunks:
            yield chunk

    send = AsyncMock(return_value=StreamingResponse(stream()))
    response = await run_with_context_retry(request(), send)
    assert [chunk async for chunk in response.body_iterator] == chunks
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_final_hook_removes_provider_history_and_internal_tool_provenance(monkeypatch):
    from open_webui.utils.context_compaction_dispatch import apply_context_compaction
    from open_webui.utils import context_compaction_v2 as v2

    req = request()
    req.app = SimpleNamespace(state=SimpleNamespace(MODELS={'model': {}}))
    payload = {
        'model': 'model',
        'previous_response_id': 'provider-history',
        'messages': [
            {
                'role': 'tool',
                'tool_call_id': 'call',
                'content': 'bounded evidence',
                '_context_message_id': 'a',
                '_context_original_key': 'raw-key',
                '_tool_image_context': True,
                '_tool_result_refs': [{'output_id': 'raw'}],
            }
        ],
    }
    seen = []

    async def prepare(req, user, body, metadata, model_id, models, **kwargs):
        seen.append(body.copy())
        return body

    monkeypatch.setattr(v2, 'prepare_v2_request', prepare)
    result = await apply_context_compaction(req, None, payload, {}, 'model')
    assert 'previous_response_id' not in seen[0] and 'previous_response_id' not in result
    assert result['messages'] == [{'role': 'tool', 'tool_call_id': 'call', 'content': 'bounded evidence'}]
