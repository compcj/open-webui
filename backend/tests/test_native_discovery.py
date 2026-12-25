"""Native model discovery should isolate bad responses to one connection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from test_native_connections_integration import transport


def gateway(transport, *responses):
    send = AsyncMock(side_effect=responses)
    transport['get_session'] = AsyncMock(return_value=SimpleNamespace(request=send))
    return send


async def discover(transport, protocol, url='https://gateway.example.test/v1'):
    return await transport['discover_native_models'](object(), url, 'synthetic', {'api_type': protocol})


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['gemini', 'anthropic'])
async def test_discovery_non_json_error_keeps_status_and_retry_headers(transport, protocol):
    response = SimpleNamespace(
        status=429,
        headers={'Retry-After': '7', 'retry-after-ms': '7000', 'X-Unrelated': 'ignored'},
        json=AsyncMock(side_effect=ValueError('unexpected gateway body')),
    )
    gateway(transport, response)
    with pytest.raises(HTTPException) as caught:
        await discover(transport, protocol)
    assert caught.value.status_code == 429
    assert caught.value.headers == {'Retry-After': '7', 'retry-after-ms': '7000'}
    assert 'unexpected gateway body' not in str(caught.value.detail)
    transport['cleanup_response'].assert_awaited_once_with(response)


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['gemini', 'anthropic'])
async def test_discovery_rejects_redirects_without_following(transport, protocol):
    response = SimpleNamespace(status=307, headers={'Location': 'https://redirect.example.test/'}, json=AsyncMock())
    send = gateway(transport, response)
    with pytest.raises(HTTPException) as caught:
        await discover(transport, protocol)
    assert caught.value.status_code == 502
    assert send.await_count == 1
    assert send.await_args.kwargs['allow_redirects'] is False
    response.json.assert_not_awaited()
    transport['cleanup_response'].assert_awaited_once_with(response)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'protocol, page',
    [
        ('gemini', {'models': [None]}),
        ('gemini', {'models': [{'name': None}]}),
        ('gemini', {'models': [{'name': 'models/m', 'supportedGenerationMethods': 'generateContent'}]}),
        ('gemini', {'models': [], 'nextPageToken': []}),
        ('anthropic', {'data': [{'id': []}]}),
        ('anthropic', {'data': [{'id': 'm', 'display_name': ['not text']}]}),
        ('anthropic', {'data': [], 'has_more': 'false', 'last_id': 'm'}),
        ('anthropic', {'data': [], 'has_more': True, 'last_id': ' '}),
    ],
)
async def test_discovery_malformed_page_fails_as_provider_error(transport, protocol, page):
    response = SimpleNamespace(status=200, headers={}, json=AsyncMock(return_value=page))
    send = gateway(transport, response)
    with pytest.raises(HTTPException) as caught:
        await discover(transport, protocol)
    assert caught.value.status_code == 502
    assert send.await_count == 1
    transport['cleanup_response'].assert_awaited_once_with(response)


@pytest.mark.asyncio
@pytest.mark.parametrize('protocol', ['gemini', 'anthropic'])
async def test_discovery_paginates_gateway_with_query(transport, protocol):
    cursor = 'next+page=/'
    if protocol == 'gemini':
        size, token = 'pageSize', 'pageToken'
        pages = [{'models': [], 'nextPageToken': cursor}, {'models': [{'name': 'models/m'}]}]
    else:
        size, token = 'limit', 'after_id'
        pages = [{'data': [], 'has_more': True, 'last_id': cursor}, {'data': [{'id': 'm'}]}]
    send = gateway(transport, *(SimpleNamespace(status=200, json=AsyncMock(return_value=p)) for p in pages))
    base = f'https://gateway.example.test/v1/?tenant=lab&{size}=4&{token}=stale'
    result = await discover(transport, protocol, base + ('&before_id=old' if protocol == 'anthropic' else ''))
    assert [model['id'] for model in result['data']] == ['m']
    assert send.await_count == 2
    for i, call in enumerate(send.await_args_list):
        parsed = urlsplit(call.kwargs['url'])
        assert parsed.path == '/v1/models'
        assert parse_qs(parsed.query) == {'tenant': ['lab'], size: ['1000'], **({token: [cursor]} if i else {})}
        assert not call.kwargs.get('params')
