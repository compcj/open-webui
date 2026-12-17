"""Run the actual Tavily configuration and routing boundaries in isolation."""

import ast
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Literal, Union
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field
from sqlalchemy import JSON, BigInteger, Column, Text, delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

BACKEND = Path(__file__).parents[1] / 'open_webui'
DEPTH_KEY = 'web.search.tavily_search_depth'
ENDPOINT_KEY = 'web.search.search1api_endpoint'


def execute_nodes(path, names, namespace):
    tree = ast.parse((BACKEND / path).read_text(encoding='utf-8'))
    nodes = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if name in names:
            if hasattr(node, 'decorator_list'):
                node.decorator_list = []
            nodes.append(node)
    nodes.insert(0, ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), path, 'exec'), namespace)
    return namespace


def provider_defaults():
    tree = ast.parse((BACKEND / 'config.py').read_text(encoding='utf-8'))
    nodes = []
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.targets[0], ast.Name):
            continue
        if node.targets[0].id.startswith(('TAVILY_', 'SEARCH1API_')):
            nodes.append(node)
        elif node.targets[0].id == 'DEFAULT_CONFIG':
            pairs = [
                (k, v)
                for k, v in zip(node.value.keys, node.value.values)
                if k.value.startswith(('web.search.tavily_', 'web.search.search1api_'))
            ]
            node.value = ast.Dict(keys=[k for k, _ in pairs], values=[v for _, v in pairs])
            nodes.append(node)
    namespace = {'os': os}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), 'config.py', 'exec'), namespace)
    return namespace['DEFAULT_CONFIG']


@pytest.mark.parametrize('env_depth', [None, 'advanced'])
def test_registered_default_uses_environment_or_basic(monkeypatch, env_depth):
    if env_depth is None:
        monkeypatch.delenv('TAVILY_SEARCH_DEPTH', raising=False)
    else:
        monkeypatch.setenv('TAVILY_SEARCH_DEPTH', env_depth)
    assert provider_defaults().get(DEPTH_KEY) == (env_depth or 'basic')


@pytest_asyncio.fixture
async def runtime(monkeypatch):
    monkeypatch.delenv('TAVILY_SEARCH_DEPTH', raising=False)
    monkeypatch.delenv('SEARCH1API_ENDPOINT', raising=False)
    base = declarative_base()
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def get_async_db(db=None):
        if db is not None:
            yield db
            return
        async with sessions() as session:
            yield session

    namespace = {
        '__name__': __name__,
        'Base': base,
        'sqlite_insert': sqlite_insert,
        'JSON': JSON,
        'BigInteger': BigInteger,
        'Column': Column,
        'Text': Text,
        'select': select,
        'delete': delete,
        'Any': Any,
        'ClassVar': ClassVar,
        'time': time,
        'get_async_db': get_async_db,
        'get_async_db_context': get_async_db,
        'jsonable_encoder': jsonable_encoder,
        'log': logging.getLogger(__name__),
        'BaseModel': BaseModel,
        'Field': Field,
        'Literal': Literal,
        'Union': Union,
        'SimpleNamespace': SimpleNamespace,
        'Depends': Depends,
        'get_admin_user': lambda: 'admin',
        'Request': Request,
        'USE_SLIM': False,
        'asyncio': asyncio,
    }
    execute_nodes(
        'models/config.py',
        {'PREVIEW_PRIVATE_PREFIX', 'PREVIEW_BASE_KEY', 'MAIN_URL_KEY', '_json_value', 'Config'},
        namespace,
    )
    execute_nodes(
        'routers/retrieval.py',
        {
            'RETRIEVAL_CONFIG_KEYS',
            'RetrievalConfig',
            'get_config_values',
            'get_retrieval_config',
            'WebConfig',
            'ConfigForm',
            'get_rag_config',
            'update_rag_config',
            'search_web',
        },
        namespace,
    )
    namespace['ConfigForm'].model_rebuild(_types_namespace=namespace)
    defaults = {key: None for key in namespace['RETRIEVAL_CONFIG_KEYS'].values()}
    defaults.update(provider_defaults())
    defaults.update({'rag.reranking_engine': 'external', 'rag.hybrid_search': False})
    namespace['Config'].configure(defaults=defaults)
    async with engine.begin() as connection:
        await connection.run_sync(base.metadata.create_all)
    app = FastAPI()
    app.state.YOUTUBE_LOADER_TRANSLATION = None
    app.get('/config')(namespace['get_rag_config'])
    app.post('/config/update')(namespace['update_rag_config'])
    namespace['app'] = app
    try:
        yield namespace
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_get_config_returns_default_basic_depth(runtime):
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.get('/config')
    assert response.status_code == 200
    assert response.json()['web'].get('TAVILY_SEARCH_DEPTH') == 'basic'


@pytest.mark.asyncio
@pytest.mark.parametrize('depth', ['ultra-fast', 'fast', 'basic', 'advanced'])
async def test_admin_update_persists_depth_and_get_reads_saved_value(runtime, depth):
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': {'TAVILY_SEARCH_DEPTH': depth}})
        saved = await client.get('/config')
    assert response.status_code == 200
    assert response.json()['web'].get('TAVILY_SEARCH_DEPTH') == depth
    assert saved.json()['web'].get('TAVILY_SEARCH_DEPTH') == depth
    assert (await runtime['Config'].get_many(DEPTH_KEY)).get(DEPTH_KEY) == depth


@pytest.mark.asyncio
async def test_saved_depth_takes_precedence_over_environment_default(runtime):
    await runtime['Config'].upsert({DEPTH_KEY: 'advanced'})
    config = await runtime['Config'].get_many(DEPTH_KEY)
    assert config[DEPTH_KEY] == 'advanced'


@pytest.mark.asyncio
@pytest.mark.parametrize('web', [{}, {'TAVILY_SEARCH_DEPTH': None}])
async def test_legacy_omission_and_null_preserve_saved_depth(runtime, web):
    await runtime['Config'].upsert({DEPTH_KEY: 'advanced'})
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': web})
    assert response.status_code == 200
    assert response.json()['web'].get('TAVILY_SEARCH_DEPTH') == 'advanced'
    assert await runtime['Config'].get(DEPTH_KEY) == 'advanced'


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_depth', ['auto', '', 'ADVANCED', 2])
async def test_invalid_depth_returns_422_without_mutating_saved_value(runtime, invalid_depth):
    await runtime['Config'].upsert({DEPTH_KEY: 'advanced'})
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': {'TAVILY_SEARCH_DEPTH': invalid_depth}})
    assert response.status_code == 422
    assert response.json()['detail'][0]['loc'] == ['body', 'web', 'TAVILY_SEARCH_DEPTH']
    assert await runtime['Config'].get(DEPTH_KEY) == 'advanced'


@pytest.mark.asyncio
@pytest.mark.parametrize('depth', ['ultra-fast', 'fast', 'basic', 'advanced'])
async def test_unified_search_router_forwards_configured_depth_by_keyword(runtime, depth):
    await runtime['Config'].upsert(
        {
            DEPTH_KEY: depth,
            'web.search.tavily_api_key': 'test-key',
            'web.search.result_count': 4,
            'web.search.domain.filter_list': ['allowed.example'],
        }
    )
    provider = Mock(return_value=['result'])
    runtime['search_tavily'] = provider
    results = await runtime['search_web'](None, 'tavily', 'query')
    assert results == ['result']
    provider.assert_called_once_with('test-key', 'query', 4, ['allowed.example'], search_depth=depth)


@pytest.mark.asyncio
async def test_unified_search_router_preserves_missing_key_error(runtime):
    await runtime['Config'].upsert({'web.search.tavily_api_key': ''})
    provider = Mock()
    runtime['search_tavily'] = provider
    with pytest.raises(Exception, match='No TAVILY_API_KEY found in environment variables'):
        await runtime['search_web'](None, 'tavily', 'query')
    provider.assert_not_called()


def test_web_config_omission_and_null_remain_optional():
    namespace = {'BaseModel': BaseModel, 'Field': Field, 'Literal': Literal}
    execute_nodes('routers/retrieval.py', {'WebConfig'}, namespace)
    namespace['WebConfig'].model_rebuild(_types_namespace=namespace)
    assert 'TAVILY_SEARCH_DEPTH' in namespace['WebConfig'].model_fields
    assert namespace['WebConfig']().TAVILY_SEARCH_DEPTH is None
    assert namespace['WebConfig'](TAVILY_SEARCH_DEPTH=None).TAVILY_SEARCH_DEPTH is None


@pytest.mark.asyncio
async def test_search_and_extract_depth_are_independent(runtime):
    await runtime['Config'].upsert({DEPTH_KEY: 'fast', 'web.search.tavily_extract_depth': 'advanced'})
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': {'TAVILY_SEARCH_DEPTH': 'ultra-fast'}})
    assert response.status_code == 200
    assert response.json()['web']['TAVILY_SEARCH_DEPTH'] == 'ultra-fast'
    assert response.json()['web']['TAVILY_EXTRACT_DEPTH'] == 'advanced'


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['search', 'ask'])
async def test_search1api_persists_and_dispatches_with_its_config(runtime, endpoint):
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post(
            '/config/update',
            json={
                'web': {
                    'SEARCH1API_API_KEY': 'synthetic-search-key',
                    'SEARCH1API_ENDPOINT': endpoint,
                    'WEB_SEARCH_RESULT_COUNT': 3,
                    'WEB_SEARCH_DOMAIN_FILTER_LIST': ['allowed.example'],
                }
            },
        )
    assert response.status_code == 200
    assert response.json()['web']['SEARCH1API_API_KEY'] == 'synthetic-search-key'
    assert response.json()['web'].get('SEARCH1API_ENDPOINT') == endpoint
    provider = AsyncMock(return_value=['result'])
    runtime['search_search1api'] = provider
    assert await runtime['search_web'](None, 'search1api', 'query') == ['result']
    provider.assert_awaited_once_with('synthetic-search-key', 'query', 3, ['allowed.example'], endpoint=endpoint)


@pytest.mark.parametrize('env_endpoint', [None, 'search', 'ask'])
def test_search1api_registered_default_uses_environment_or_search(monkeypatch, env_endpoint):
    if env_endpoint is None:
        monkeypatch.delenv('SEARCH1API_ENDPOINT', raising=False)
    else:
        monkeypatch.setenv('SEARCH1API_ENDPOINT', env_endpoint)
    assert provider_defaults().get(ENDPOINT_KEY) == (env_endpoint or 'search')


@pytest.mark.asyncio
async def test_search1api_default_and_saved_precedence_roundtrip(runtime, monkeypatch):
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        assert (await client.get('/config')).json()['web'].get('SEARCH1API_ENDPOINT') == 'search'
        response = await client.post('/config/update', json={'web': {'SEARCH1API_ENDPOINT': 'ask'}})
        assert response.status_code == 200
        monkeypatch.setenv('SEARCH1API_ENDPOINT', 'search')
        runtime['Config'].configure(defaults={**runtime['Config'].DEFAULTS, **provider_defaults()})
        saved = await client.get('/config')
    assert saved.json()['web'].get('SEARCH1API_ENDPOINT') == 'ask'
    assert await runtime['Config'].get(ENDPOINT_KEY) == 'ask'


@pytest.mark.asyncio
@pytest.mark.parametrize('web', [{}, {'SEARCH1API_ENDPOINT': None}])
async def test_search1api_omission_and_null_preserve_saved_endpoint(runtime, web):
    await runtime['Config'].upsert({ENDPOINT_KEY: 'ask'})
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': web})
    assert response.status_code == 200
    assert response.json()['web'].get('SEARCH1API_ENDPOINT') == 'ask'
    assert await runtime['Config'].get(ENDPOINT_KEY) == 'ask'


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['auto', '', 'ASK', '/ask', 2])
async def test_search1api_invalid_endpoint_returns_422_without_mutation(runtime, invalid):
    await runtime['Config'].upsert({ENDPOINT_KEY: 'ask'})
    async with AsyncClient(transport=ASGITransport(app=runtime['app']), base_url='http://test') as client:
        response = await client.post('/config/update', json={'web': {'SEARCH1API_ENDPOINT': invalid}})
    assert response.status_code == 422
    assert response.json()['detail'][0]['loc'] == ['body', 'web', 'SEARCH1API_ENDPOINT']
    assert await runtime['Config'].get(ENDPOINT_KEY) == 'ask'


@pytest.mark.asyncio
async def test_search1api_default_endpoint_is_forwarded_by_shared_router(runtime):
    await runtime['Config'].upsert({'web.search.search1api_api_key': 'synthetic-key'})
    provider = AsyncMock(return_value=[])
    runtime['search_search1api'] = provider
    assert await runtime['search_web'](None, 'search1api', 'query') == []
    assert provider.await_args.kwargs == {'endpoint': 'search'}
