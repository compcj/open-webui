"""Real terminal router requests with isolated auth/storage and an upstream transport double."""

import ast
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote, urlsplit

import aiohttp
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

BACKEND = Path(__file__).parents[1] / 'open_webui'
SECRET = 'synthetic-terminal-link-secret'


def load(name, path, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, BACKEND / path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class Content:
    def __init__(self, data):
        self.data = data
        self.offset = 0

    async def read(self, size=-1):
        end = len(self.data) if size < 0 else self.offset + size
        chunk = self.data[self.offset : end]
        self.offset += len(chunk)
        return chunk

    async def iter_chunked(self, size):
        while chunk := await self.read(size):
            yield chunk

    def iter_any(self):
        return self.iter_chunked(65536)


class Upstream:
    def __init__(self, data=b'<html><script>bad()</script></html>', mime='text/html', status=200):
        self.status = status
        self.content = Content(data)
        self.headers = {
            'content-type': mime,
            'Set-Cookie': 'token=bad',
            'Refresh': '0;url=https://evil.test',
            'Content-Security-Policy': 'sandbox allow-scripts allow-same-origin',
        }
        self.released = False
        self.buffered = False

    async def read(self):
        self.buffered = True
        return await self.content.read()

    def release(self):
        self.released = True


@pytest.fixture
def api(monkeypatch):
    connection = {
        'id': 'terminal-1',
        'url': 'https://terminal.test',
        'key': 'terminal-secret',
        'server_type': 'orchestrator',
        'config': {'contexts': {'chat': {'context_id': 'chat_id'}}},
    }
    config = SimpleNamespace(
        get=AsyncMock(side_effect=lambda key, default=None: [connection] if key == 'machines.connections' else default)
    )
    # Bind the storage double to the real table API so deleted methods cannot
    # silently keep HTTP and WebSocket tests passing.
    table = next(
        node
        for node in ast.parse((BACKEND / 'models/chats.py').read_text(encoding='utf-8')).body
        if isinstance(node, ast.ClassDef) and node.name == 'ChatTable'
    )
    methods = [node.name for node in table.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    chats = Mock(spec_set=methods)
    chats.get_accessible_chat_by_id = AsyncMock(return_value=object())
    access = AsyncMock(return_value=True)

    async def verified(request: Request):
        identity = request.headers.get('authorization') or request.cookies.get('token')
        if not identity:
            raise HTTPException(401, 'Not authenticated')
        return SimpleNamespace(id='user-2' if identity == 'other' else 'user-1', role='user')

    async def get_terminal_connections(user):
        return await config.get('machines.connections', [])

    def get_terminal_client(url, user_id, service='open_terminal', **kwargs):
        return aiohttp.ClientSession(**kwargs)

    for name, values in {
        'open_webui.config': {
            'MACHINE_PROXY_HEADERS': {'Content-Type': 'text/html', 'content-security-policy': 'unsafe'}
        },
        'open_webui.env': {
            'AIOHTTP_CLIENT_SESSION_SSL': True,
            'DATA_DIR': BACKEND,
            'DOCKER': False,
            'UVICORN_WORKERS': 1,
            'AIOHTTP_CLIENT_TIMEOUT_MACHINE': 5,
            'ENABLE_TOOL_SERVERS': True,
            'WEBUI_SECRET_KEY': SECRET,
        },
        'open_webui.events': {'EVENTS': SimpleNamespace(), 'publish_event': AsyncMock()},
        'open_webui.models.config': {'Config': config},
        'open_webui.models.chats': {'Chats': chats},
        'open_webui.models.access_grants': {'AccessGrants': SimpleNamespace()},
        'open_webui.models.groups': {'Groups': SimpleNamespace(get_groups_by_member_id=AsyncMock(return_value=[]))},
        'open_webui.utils.access_control': {'has_connection_access': access, 'validate_access_grants': AsyncMock()},
        'open_webui.utils.auth': {
            'get_verified_user': verified,
            'get_admin_user': verified,
            'decode_token': lambda token: None,
            'get_verified_user_by_token': AsyncMock(return_value=None),
        },
        'open_webui.utils.browser': {
            'browser_access': AsyncMock(side_effect=AssertionError('Unexpected browser relay')),
            'browser_ticket': AsyncMock(side_effect=AssertionError('Unexpected browser ticket')),
        },
        'open_webui.utils.tether': {
            'RelayInterrupted': type('RelayInterrupted', (RuntimeError,), {}),
            'get_terminal_connections': get_terminal_connections,
            'get_machine_connections': get_terminal_connections,
            'get_terminal_client': get_terminal_client,
        },
    }.items():
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.syspath_prepend(str(BACKEND.parent))
    for name in ('open_webui', 'open_webui.utils'):
        package = ModuleType(name)
        package.__path__ = [str(BACKEND if name == 'open_webui' else BACKEND / 'utils')]
        monkeypatch.setitem(sys.modules, name, package)
    codec = ModuleType('open_webui.utils.json_codec')
    codec.JSONCodec = json
    monkeypatch.setitem(sys.modules, codec.__name__, codec)
    headers_module = ModuleType('open_webui.utils.headers')
    headers_module.Any = object
    functions = [
        node
        for node in ast.parse((BACKEND / 'utils/headers.py').read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name in {'bearer_auth_header', 'normalize_bearer_token'}
    ]
    exec(compile(ast.Module(body=functions, type_ignores=[]), '<header helpers>', 'exec'), headers_module.__dict__)
    monkeypatch.setitem(sys.modules, headers_module.__name__, headers_module)
    load('open_webui.utils.chat_id', 'utils/chat_id.py', monkeypatch)
    load('open_webui.utils.machines', 'utils/machines/__init__.py', monkeypatch)
    tunnel = ModuleType('open_webui.utils.machines.tunnel')
    tunnel.get_tunnel = AsyncMock(return_value=None)
    monkeypatch.setitem(sys.modules, tunnel.__name__, tunnel)
    load('open_webui.utils.terminals', 'utils/terminals.py', monkeypatch)
    policy = load('open_webui.utils.terminal_files', 'utils/terminal_files.py', monkeypatch)
    templates = load('open_webui.routers.templates', 'routers/templates.py', monkeypatch)
    preview = load('open_webui.routers.terminal_preview', 'routers/terminal_preview.py', monkeypatch)
    router = load('terminal_router_test', 'routers/machines.py', monkeypatch)

    # These transport tests exercise signed context, login and ACL revocation with a resolved
    # connection. The managed template catalog and actor/instance lookup are tested separately.
    async def resolve_connection(user, server_id, metadata, request=None):
        if server_id != connection['id'] or not connection.get('enabled', True):
            return None
        if not await access(user, connection):
            raise HTTPException(403, 'Terminal access denied')
        return connection

    monkeypatch.setattr(router, 'find_terminal_connection', resolve_connection)
    state = SimpleNamespace(response=Upstream(), calls=[], closed=0)

    class Session:
        async def request(self, **kwargs):
            state.calls.append(kwargs)
            return state.response

        async def close(self):
            state.closed += 1

    monkeypatch.setattr(router.aiohttp, 'ClientSession', lambda **kwargs: Session())
    app = FastAPI()
    app.include_router(router.router, prefix='/api/v1/machines')
    app.include_router(router.router, prefix='/api/v1/terminals')
    client = TestClient(app)

    def urls(path='/work/报告.svg', **kwargs):
        return policy.add_file_delivery_links(
            {'path': path, 'exists': True},
            server_id='terminal-1',
            owner_id='user-1',
            metadata=kwargs.get('metadata', {'chat_id': 'chat-1'}),
            context_id=kwargs.get('context_id', 'chat:chat-1'),
            base_url=router.get_terminal_server_url(connection),
            secret=SECRET,
        )

    return SimpleNamespace(
        client=client,
        state=state,
        urls=urls,
        connection=connection,
        access=access,
        chats=chats,
        router=router,
        preview=preview,
        templates=templates,
        policy=policy,
        app=app,
    )


def test_managed_connections_preview_tickets_and_generic_proxy_have_distinct_http_routes(api, monkeypatch):
    headers = {'Authorization': 'owner'}
    monkeypatch.setattr(api.templates, 'get_connection', AsyncMock(return_value=api.connection))
    monkeypatch.setattr(api.templates, 'has_connection_write_access', AsyncMock(return_value=True))
    managed = api.client.get('/api/v1/terminals/templates/connections', headers=headers)
    assert managed.status_code == 200 and managed.json() == [{'id': 'terminal-1', 'name': 'terminal-1'}]

    ticket = api.client.post('/api/v1/terminals/terminal-1/preview-tickets', headers=headers, json={})
    assert ticket.status_code == 422 and any(error['loc'] == ['body', 'kind'] for error in ticket.json()['detail'])
    assert not api.state.calls

    missing = api.client.get('/api/v1/terminals/missing/files/list', headers=headers)
    assert missing.status_code == 404 and missing.json()['detail'] == 'Terminal server not found'


@pytest.mark.asyncio
@pytest.mark.parametrize('root_path', ['', '/webui'])
@pytest.mark.parametrize('api_name', ['machines', 'terminals'])
async def test_uvicorn_access_logs_hide_file_refs_while_downloads_and_images_remain_authorized(
    api, caplog, root_path, api_name
):
    import asyncio
    import logging
    import socket

    import uvicorn
    from httpx import AsyncClient
    from open_webui.utils.terminal_preview import PreviewHostMiddleware

    audit_uris = []

    @api.app.middleware('http')
    async def capture_uri(request, call_next):
        audit_uris.append(request.scope.get('safe_log_path') or str(request.url))
        return await call_next(request)

    api.app.add_middleware(PreviewHostMiddleware, settings=AsyncMock(return_value={}))
    urls = api.urls('/work/image.svg')
    urls = {
        key: value.replace('/api/v1/machines/', f'/api/v1/{api_name}/') if isinstance(value, str) else value
        for key, value in urls.items()
    }
    ref = urlsplit(urls['download_url']).query.split('=', 1)[1]
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
    logger = logging.getLogger('uvicorn.access')
    server = uvicorn.Server(uvicorn.Config(api.app, http='h11', lifespan='off', log_config=None, root_path=root_path))
    with socket.socket() as listener, caplog.at_level(logging.INFO, logger=logger.name):
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        logger.addHandler(caplog.handler)
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            async with AsyncClient(base_url=f'http://127.0.0.1:{port}', trust_env=False) as client:
                for kind, mime in [('download', 'application/octet-stream'), ('image', 'image/svg+xml')]:
                    api.state.response = Upstream(svg, 'image/svg+xml')
                    response = await client.get(urls[kind + '_url'], headers={'Authorization': 'owner'})
                    assert response.status_code == 200 and response.content == svg
                    assert response.headers['content-type'] == mime
                    denied = await client.get(urls[kind + '_url'], headers={'Authorization': 'other'})
                    assert denied.status_code == 403
                assert (await client.get('/docs?trace=visible')).status_code == 200
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, 10)
            finally:
                logger.removeHandler(caplog.handler)

    messages = [record.getMessage() for record in caplog.records if record.name == logger.name]
    assert any('/docs?trace=visible' in message for message in messages)
    for kind in ('download', 'image'):
        assert any('/files/' + kind in message for message in messages)
    assert len(api.state.calls) == 2
    assert all(ref not in uri for uri in [*messages, *audit_uris])


def test_download_is_authenticated_bound_and_streamed(api):
    url = api.urls()['download_url']
    assert api.client.get(url).status_code == 401
    assert api.client.get(url, headers={'Authorization': 'other'}).status_code == 403
    assert not api.state.calls
    response = api.client.get(url, headers={'Authorization': 'owner', 'X-Session-Id': 'attacker-chat'})
    assert response.status_code == 200
    assert response.content.startswith(b'<html>')
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'].startswith('attachment;')
    assert 'set-cookie' not in response.headers and 'refresh' not in response.headers
    assert 'allow-scripts' not in response.headers['content-security-policy']
    call = api.state.calls[0]
    assert call['headers']['X-User-Id'] == 'user-1'
    assert call['headers']['X-Session-Id'] == 'chat-1'
    assert call['headers']['X-Terminal-Context-Id'] == 'chat:chat-1'
    assert call['allow_redirects'] is False
    assert urlsplit(str(call['url'])).path == '/files/view'
    assert not api.state.response.buffered
    assert api.state.response.released and api.state.closed == 1


@pytest.mark.parametrize('change', ['terminal', 'signature', 'disabled', 'access', 'chat', 'context'])
def test_revoked_or_tampered_links_are_denied_before_upstream(api, change):
    url = api.urls()['download_url']
    if change == 'terminal':
        url = url.replace('/terminal-1/', '/terminal-2/')
    elif change == 'signature':
        url += 'x'
    elif change == 'disabled':
        api.connection['enabled'] = False
    elif change == 'access':
        api.access.return_value = False
    elif change == 'chat':
        api.chats.get_accessible_chat_by_id.return_value = None
    else:
        api.connection['config']['contexts']['chat'] = {'context_id': 'default'}
    assert api.client.get(url, headers={'Authorization': 'owner'}).status_code in (403, 404)
    assert not api.state.calls


def test_display_file_link_rejects_a_replaced_terminal_endpoint(api):
    api.state.response = Upstream(json.dumps({'exists': True, 'path': '/work/report.svg'}).encode(), 'application/json')
    response = api.client.post(
        '/api/v1/terminals/terminal-1/chats/chat-1/files/display', headers={'Authorization': 'owner'}
    )
    assert response.status_code == 200
    download = response.json()['download_url']
    assert len(api.state.calls) == 1

    api.connection['url'] = 'https://other-terminal.test'
    assert api.client.get(download, headers={'Authorization': 'owner'}).status_code == 403
    assert len(api.state.calls) == 1


def test_pre_upgrade_file_link_keeps_its_actor_and_context_checks(api):
    legacy = {
        'v': 1,
        'owner_id': 'user-1',
        'server_id': 'terminal-1',
        'path': '/work/file.txt',
        'chat_id': 'chat-1',
        'context_id': 'chat:chat-1',
    }
    reference = api.policy._serializer(SECRET).dumps(legacy)
    url = '/api/v1/terminals/terminal-1/files/download?ref=' + reference
    assert api.client.get(url, headers={'Authorization': 'owner'}).status_code == 200
    assert api.client.get(url, headers={'Authorization': 'other'}).status_code == 403
    assert len(api.state.calls) == 1


def test_image_svg_keeps_security_headers_for_img_and_direct_navigation(api):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="20" height="20"/></svg>'
    api.state.response = Upstream(svg, 'text/html')
    api.client.cookies.set('token', 'owner')
    response = api.client.get(api.urls()['image_url'])
    assert response.status_code == 200 and response.content == svg
    assert response.headers['content-type'] == 'image/svg+xml'
    assert "script-src 'none'" in response.headers['content-security-policy']
    assert api.state.response.released and api.state.closed == 1


def test_spoofed_image_is_rejected(api):
    api.state.response.headers['content-type'] = 'image/png'
    response = api.client.get(api.urls('/a.png')['image_url'], headers={'Authorization': 'owner'})
    assert response.status_code == 415
    assert api.state.closed == 1


@pytest.mark.parametrize(
    'path,mime',
    [
        ('files/view?path=/a.html', 'text/html'),
        ('files/serve/a.js', 'application/javascript'),
        ('anything', 'application/xhtml+xml'),
    ],
)
def test_legacy_proxy_cannot_serve_active_content(api, path, mime):
    api.state.response.headers['content-type'] = mime
    response = api.client.get(
        '/api/v1/terminals/terminal-1/' + path, headers={'Authorization': 'owner', 'X-Session-Id': 'chat-1'}
    )
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'].startswith('attachment;')
    assert response.headers['x-content-type-options'] == 'nosniff'


def test_port_proxy_denied_even_encoded(api):
    for path in ['proxy/8000/', '%2570roxy/8000/']:
        response = api.client.get('/api/v1/terminals/terminal-1/' + path, headers={'Authorization': 'owner'})
        assert response.status_code == 403
    assert not api.state.calls


@pytest.mark.parametrize(
    'path',
    [
        'pro%09xy/8000/',
        'fi%0Dles/view',
        'fi%250Ales/view',
        'files/view%23ignored',
        'api/config%3fignored',
        '%00proxy/8000',
    ],
)
def test_proxy_rejects_url_normalization_bypasses(api, path):
    assert api.router._sanitize_proxy_path(unquote(path)) is None
    response = api.client.get('/api/v1/terminals/terminal-1/' + path, headers={'Authorization': 'owner'})
    # Starlette may reject a decoded newline before the route is matched.
    assert response.status_code in (400, 404)
    assert not api.state.calls


@pytest.mark.parametrize('status,expected', [(302, 502), (404, 404), (403, 403), (500, 502)])
def test_upstream_errors_do_not_forward_html_or_secrets(api, status, expected):
    api.state.response.status = status
    api.state.response.headers['Location'] = 'https://external.test/?secret=private'
    response = api.client.get(api.urls()['download_url'], headers={'Authorization': 'owner'})
    assert response.status_code == expected
    assert response.headers['content-type'].startswith('application/json')
    assert 'private' not in response.text and 'location' not in response.headers
    assert api.state.response.released and api.state.closed == 1


def test_proxy_display_enriches_real_file_metadata(api):
    api.state.response = Upstream(b'{"path":"/work/plot.svg","exists":true}', 'application/json')
    response = api.client.get(
        '/api/v1/terminals/terminal-1/files/display?path=plot.svg',
        headers={'Authorization': 'owner', 'X-Session-Id': 'chat-1'},
    )
    assert response.status_code == 200
    data = response.json()
    assert data['owner_id'] == 'user-1'
    assert '/files/image?ref=' in data['image_url']


def test_temporary_context_follows_terminal_policy(api):
    url = api.urls(metadata={'chat_id': 'temporary:session'}, context_id=None)['download_url']
    assert api.client.get(url, headers={'Authorization': 'owner'}).status_code == 409
    api.connection['config']['contexts']['chat'] = {'context_id': 'default'}
    assert api.client.get(url, headers={'Authorization': 'owner'}).status_code == 200


def test_control_api_without_chat_stays_available(api):
    api.state.response = Upstream(b'{"features":{"files":true}}', 'application/json')
    response = api.client.get('/api/v1/terminals/terminal-1/api/config', headers={'Authorization': 'owner'})
    assert response.status_code == 200
    assert response.json()['features']['files'] is True
    assert 'content-disposition' not in response.headers


def test_file_api_requires_saved_context_when_configured(api):
    response = api.client.get(
        '/api/v1/terminals/terminal-1/files/display?path=/a.svg', headers={'Authorization': 'owner'}
    )
    assert response.status_code == 409 and not api.state.calls


@pytest.mark.parametrize('path', ['files/view/', 'files/serve', 'files/archive/'])
def test_raw_json_file_is_always_an_attachment(api, path):
    api.state.response = Upstream(b'{"secret":"synthetic"}', 'application/json')
    response = api.client.get(
        '/api/v1/terminals/terminal-1/' + path, headers={'Authorization': 'owner', 'X-Session-Id': 'chat-1'}
    )
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'].startswith('attachment;')


@pytest.mark.parametrize('size', [0, 5 * 1024 * 1024])
def test_empty_and_large_downloads_preserve_bytes_and_release_connection(api, size):
    data = b'x' * size
    api.state.response = Upstream(data, 'application/octet-stream')
    response = api.client.get(api.urls('/work/file.bin')['download_url'], headers={'Authorization': 'owner'})
    assert response.status_code == 200 and response.content == data
    assert not api.state.response.buffered and api.state.response.released
    assert api.state.closed == 1


def test_sse_is_preserved_with_inert_headers(api):
    api.state.response = Upstream(b'data: {"value":1}\n\n', 'text/event-stream')
    response = api.client.get('/api/v1/terminals/terminal-1/api/events', headers={'Authorization': 'owner'})
    assert response.status_code == 200 and response.text == 'data: {"value":1}\n\n'
    assert response.headers['content-type'] == 'text/event-stream'
    assert 'content-disposition' not in response.headers


@pytest.mark.asyncio
async def test_closing_stream_early_releases_connection(api):
    api.state.response = Upstream(b'x' * (3 * 65536), 'application/octet-stream')
    url = urlsplit(api.urls('/a.bin')['download_url'])
    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': url.path,
            'query_string': url.query.encode(),
            'headers': [],
            'app': api.app,
        },
        receive=AsyncMock(return_value={'type': 'http.request', 'body': b''}),
    )
    response = await api.router._proxy_http(
        'terminal-1', 'files/view', request, SimpleNamespace(id='user-1'), reference=request.query_params['ref']
    )
    stream = response.body_iterator
    assert len(await anext(stream)) == 65536
    await stream.aclose()
    await response.background()
    assert api.state.response.content.offset == 65536
    assert api.state.response.released and api.state.closed == 1


@pytest.mark.parametrize('error,status', [(TimeoutError(), 504), (ConnectionError(), 502)])
def test_offline_terminal_returns_safe_error_and_closes_session(api, monkeypatch, error, status):
    session = SimpleNamespace(request=AsyncMock(side_effect=error), close=AsyncMock())
    monkeypatch.setattr(api.router.aiohttp, 'ClientSession', lambda **kwargs: session)
    response = api.client.get(api.urls()['download_url'], headers={'Authorization': 'owner'})
    assert response.status_code == status
    assert response.json()['detail'].startswith('Terminal')
    session.close.assert_awaited_once()


def test_image_size_limit_does_not_limit_download(api, monkeypatch):
    monkeypatch.setattr(api.router, 'MAX_IMAGE_BYTES', 16)
    data = b'x' * 32
    api.state.response = Upstream(data, 'image/svg+xml')
    response = api.client.get(api.urls()['image_url'], headers={'Authorization': 'owner'})
    assert response.status_code == 413 and api.state.response.released
    api.state.response = Upstream(data, 'image/svg+xml')
    response = api.client.get(api.urls()['download_url'], headers={'Authorization': 'owner'})
    assert response.status_code == 200 and response.content == data


@pytest.mark.parametrize('site', ['cross-site', 'same-site'])
def test_cross_origin_embedding_and_cors_reads_are_denied(api, site):
    # CORP alone does not cover CORS-enabled img/fetch requests when the app's
    # global CORS middleware allows credentials. Fetch Metadata closes that gap.
    for mode in ('cors', 'no-cors'):
        response = api.client.get(
            api.urls()['image_url'],
            headers={
                'Authorization': 'owner',
                'Sec-Fetch-Site': site,
                'Sec-Fetch-Mode': mode,
            },
        )
        assert response.status_code == 403
    assert not api.state.calls
    response = api.client.get(
        api.urls()['download_url'],
        headers={
            'Authorization': 'owner',
            'Sec-Fetch-Site': site,
            'Sec-Fetch-Mode': 'navigate',
        },
    )
    assert response.status_code == 200


def test_cross_origin_file_read_denied_without_fetch_metadata(api):
    api.app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_credentials=True)
    api.client.cookies.set('token', 'owner')
    response = api.client.get(api.urls()['download_url'], headers={'Origin': 'http://other.example.test'})
    assert response.status_code == 403 and not api.state.calls
    response = api.client.get(api.urls()['download_url'], headers={'Origin': 'http://testserver'})
    assert response.status_code == 200


def test_signed_automation_uses_original_context(api):
    api.connection['config']['contexts']['automation'] = {'context_id': 'automation_id'}
    url = api.urls(metadata={'chat_id': 'chat-1', 'automation_id': 'job-1'}, context_id='automation:job-1')[
        'download_url'
    ]
    response = api.client.get(url, headers={'Authorization': 'owner', 'X-Session-Id': 'other-chat'})
    assert response.status_code == 200
    assert api.state.calls[0]['headers']['X-Terminal-Context-Id'] == 'automation:job-1'
    api.connection['config']['contexts']['automation'] = False
    assert api.client.get(url, headers={'Authorization': 'owner'}).status_code == 403


def test_session_terminal_auth_can_use_cookie_authenticated_image(api):
    api.connection['auth_type'] = 'session'
    api.client.cookies.set('token', 'synthetic-owner-token')
    response = api.client.get(api.urls()['download_url'])
    assert response.status_code == 200
    assert api.state.calls[0]['headers']['Authorization'] == 'Bearer synthetic-owner-token'
    assert 'synthetic-owner-token' not in api.urls()['download_url']


def test_oauth_terminal_auth_is_resolved_on_each_access(api):
    api.connection['auth_type'] = 'system_oauth'
    api.client.cookies.set('token', 'owner')
    api.client.cookies.set('oauth_session_id', 'synthetic-session')
    resolver = AsyncMock(return_value={'access_token': 'synthetic-upstream-token'})
    api.app.state.oauth_manager = SimpleNamespace(get_oauth_token=resolver)
    response = api.client.get(api.urls()['download_url'])
    assert response.status_code == 200
    resolver.assert_awaited_once_with('user-1', 'synthetic-session')
    assert api.state.calls[0]['headers']['Authorization'] == 'Bearer synthetic-upstream-token'


@pytest.mark.asyncio
async def test_upstream_stream_failure_releases_connection(api):
    async def broken_stream(size):
        yield b'first bytes'
        raise api.router.aiohttp.ClientPayloadError('synthetic interruption')

    api.state.response.content.iter_chunked = broken_stream
    url = urlsplit(api.urls('/a.bin')['download_url'])
    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': url.path,
            'query_string': url.query.encode(),
            'headers': [],
            'app': api.app,
        },
        receive=AsyncMock(return_value={'type': 'http.request', 'body': b''}),
    )
    response = await api.router._proxy_http(
        'terminal-1', 'files/view', request, SimpleNamespace(id='user-1'), reference=request.query_params['ref']
    )
    assert await anext(response.body_iterator) == b'first bytes'
    with pytest.raises(api.router.aiohttp.ClientPayloadError):
        await anext(response.body_iterator)
    assert api.state.response.released and api.state.closed == 1


@pytest.mark.parametrize('path', ['api/v1/status', 'api/v1/policies', 'api/v1/terminals/x', '%2561pi/v1/status'])
def test_proxy_blocks_terminal_admin_endpoints(api, path):
    response = api.client.get(
        '/api/v1/terminals/terminal-1/' + path, headers={'Authorization': 'owner', 'X-Session-Id': 'chat-1'}
    )
    assert response.status_code == 403
    assert not api.state.calls


@pytest.mark.parametrize('auth_type', ['bearer', 'session', 'system_oauth'])
@pytest.mark.parametrize('forward', [False, True])
def test_proxy_cookies_require_explicit_forwarding(api, auth_type, forward):
    api.connection.update(auth_type=auth_type, forward_cookies=forward)
    api.client.cookies.set('token', 'owner')
    api.client.cookies.set('unrelated', 'private-session')
    response = api.client.get(
        '/api/v1/terminals/terminal-1/api/config', headers={'Authorization': 'owner', 'X-Session-Id': 'chat-1'}
    )
    assert response.status_code == 200
    assert bool(api.state.calls[0]['cookies']) is forward


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed', [False, True])
async def test_websocket_saved_chat_uses_current_live_access_api(api, monkeypatch, allowed):
    user = SimpleNamespace(id='user-1', role='user')
    monkeypatch.setattr(api.router, '_resolve_terminal_access', AsyncMock(return_value=(user, api.connection)))
    api.chats.get_accessible_chat_by_id.return_value = object() if allowed else None
    socket = SimpleNamespace(
        headers={},
        query_params={},
        state=SimpleNamespace(),
        receive_text=AsyncMock(return_value=json.dumps({'type': 'auth', 'token': 'owner', 'chat_id': 'chat-1'})),
        close=AsyncMock(),
    )
    result = await api.router._resolve_authenticated_connection(socket, 'terminal-1')
    if allowed:
        assert result == (user, api.connection, 'chat-1', 'owner')
        socket.close.assert_not_awaited()
    else:
        assert result is None
        socket.close.assert_awaited_once_with(code=4003, reason='Chat access denied')
    api.chats.get_accessible_chat_by_id.assert_awaited_once_with('chat-1', user)


@pytest.mark.asyncio
async def test_open_websocket_rechecks_chat_access_after_revocation(api):
    user = SimpleNamespace(id='user-1', role='user')
    api.chats.get_accessible_chat_by_id.side_effect = [object(), None]
    socket = SimpleNamespace(close=AsyncMock(), headers={}, query_params={})
    source = ast.parse((BACKEND / 'routers/machines.py').read_text(encoding='utf-8'))
    watcher = next(
        node for node in ast.walk(source) if isinstance(node, ast.AsyncFunctionDef) and node.name == '_watch_access'
    )
    namespace = {
        'asyncio': SimpleNamespace(sleep=AsyncMock()),
        '_resolve_terminal_access': AsyncMock(return_value=(user, api.connection)),
        '_temporary_terminal_scope': api.router._temporary_terminal_scope,
        'HTTPException': HTTPException,
        'Chats': api.chats,
        'is_saved_chat_id': api.router.is_saved_chat_id,
        'chat_id': 'chat-1',
        'server_id': 'terminal-1',
        'token': 'owner',
        'ws': socket,
        'log': api.router.log,
    }
    exec(compile(ast.Module(body=[watcher], type_ignores=[]), 'terminal_access_watch', 'exec'), namespace)
    await namespace['_watch_access']()
    assert api.chats.get_accessible_chat_by_id.await_count == 2
    api.chats.get_accessible_chat_by_id.assert_awaited_with('chat-1', user)
    socket.close.assert_awaited_once_with(code=4003, reason='Chat access denied')
