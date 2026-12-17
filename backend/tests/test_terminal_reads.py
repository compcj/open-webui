"""Authorize terminal reads and preserve safe fallback/pagination without app imports."""

import asyncio
import hashlib
import logging
import ntpath
import posixpath
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote, unquote

import pytest

from test_skill_discovery_policy import compile_nodes
from open_webui.utils.skill_files import SKILL_CONTENT_MAX_CHARS, skill_overview


@pytest.fixture
def runtime(monkeypatch):
    config = SimpleNamespace(get=AsyncMock(return_value=[]), get_many=AsyncMock(return_value={}), direct=True)

    def config_value(key, default=None):
        if key == 'machines.connections':
            return config.get.return_value
        if key == 'direct.integrations.enable':
            return config.direct
        return default

    config.get.side_effect = config_value

    async def get_terminal_connections(user):
        return await config.get('machines.connections', [])

    access = AsyncMock(return_value=False)
    permission = AsyncMock(return_value=True)
    for name, values in {
        'open_webui.env': {
            'AIOHTTP_CLIENT_SESSION_TOOL_SERVER_SSL': True,
            'AIOHTTP_CLIENT_TIMEOUT_MACHINE': 5,
        },
        'open_webui.models.config': {'Config': config},
        'open_webui.models.groups': {'Groups': SimpleNamespace(get_groups_by_member_id=AsyncMock(return_value=[]))},
        'open_webui.models.users': {'UserModel': SimpleNamespace},
        'open_webui.utils.access_control': {'has_connection_access': access, 'has_permission': permission},
        'open_webui.utils.tools': {'build_tool_server_headers': AsyncMock(return_value=({}, {}))},
        'open_webui.utils.tether': {
            'get_terminal_connections': get_terminal_connections,
            'get_terminal_client': AsyncMock(side_effect=AssertionError('Unexpected terminal network request')),
        },
        'open_webui.utils.headers': {
            'bearer_auth_header': lambda key: {'Authorization': f'Bearer {key}'} if key else {}
        },
    }.items():
        module = ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
    ns = {
        'LEGACY_KEYS': {'machine_id': 'terminal_id'},
        'MACHINE_PREFIX': 'machine:',
        'LEGACY_MACHINE_PREFIX': 'terminal:',
        'asyncio': asyncio,
        'hashlib': hashlib,
        'log': logging.getLogger(__name__),
        'ntpath': ntpath,
        'posixpath': posixpath,
        'quote': quote,
        'ENABLE_TOOL_SERVERS': True,
        'AIOHTTP_CLIENT_TIMEOUT_MACHINE': 5,
        'MAX_AGENTS_MD_BYTES': 32768,
        'SKILL_CONTENT_MAX_CHARS': SKILL_CONTENT_MAX_CHARS,
        'skill_overview': skill_overview,
        'terminal_context_config': lambda *args: {},
        'terminal_context_id': lambda *args: None,
        'terminal_context_available': lambda *args: True,
        'get_machine_url': lambda connection: connection['url'],
        'TERMINAL_CONTEXT_HEADER': 'X-Terminal-Context-Id',
    }

    async def find_connection(user, selector, metadata, request=None):
        from open_webui.utils.access_control import has_connection_access
        from open_webui.utils.tether import get_terminal_connections

        for item in await get_terminal_connections(user):
            if item.get('id') == selector and item.get('enabled', True) and await has_connection_access(user, item):
                return item
        return None

    ns.update(find_machine_connection=find_connection, machine_headers=lambda _: {})
    compile_nodes('utils/skill_files.py', {'skill_content_page'}, ns)
    ns['bounded_skill_manifest'] = lambda entries, key: {key: entries}
    compile_nodes(
        'utils/machines/__init__.py',
        {
            'machine_id_of',
            'is_machine_ref',
            'get_machine_json',
            'resolve_machine_connection',
            'get_machine_request_info',
            '_get_machine_request_info',
            'can_use_personal_terminal',
            'get_machine_skills',
            'get_machine_skill',
            'load_machine_skill',
            'get_machine_agents_md',
            'machine_skills_auto_discovery',
        },
        ns,
    )
    return SimpleNamespace(ns=ns, config=config, access=access, permission=permission)


@pytest.mark.asyncio
async def test_template_header_identity_is_server_resolved_and_legacy_context_stays_internal(runtime):
    ns = runtime.ns
    compile_nodes('utils/machines/__init__.py', {'machine_headers', 'resolved_terminal_context'}, ns)
    connection = {
        'template_id': 'sandbox',
        'terminal_context': {'user_id': 'actor', 'chat_id': 'c', 'model_id': 'm'},
        'context_id': 'model:m',
    }
    ns['find_machine_connection'] = AsyncMock(return_value=connection)
    tools = sys.modules['open_webui.utils.tools']
    tools.build_tool_server_headers.return_value = (
        {
            'Authorization': 'Bearer synthetic',
            'x-user-id': 'other',
            'x-terminal-context-id': 'old',
            'x-terminal-model-id': 'other',
        },
        {},
    )
    found, headers, _ = await ns['resolve_machine_connection'](
        object(), SimpleNamespace(id='actor', role='user'), {'terminal_id': 'template:server:sandbox', 'chat_id': 'c'}
    )
    assert {key.lower(): value for key, value in headers.items()} == {
        'authorization': 'Bearer synthetic',
        'accept': 'application/json',
        'x-user-id': 'actor',
        'x-terminal-template-id': 'sandbox',
        'x-terminal-chat-id': 'c',
        'x-terminal-model-id': 'm',
        'x-session-id': 'c',
    }
    assert ns['resolved_terminal_context'](found, headers) == 'model:m'


@pytest.mark.asyncio
async def test_personal_reads_are_executed_in_own_browser(runtime):
    call = AsyncMock(return_value={'data': {'content': 'instructions'}})
    result = await runtime.ns['get_machine_json'](
        object(),
        SimpleNamespace(id='owner', role='user'),
        {'terminal_id': 'https://personal.test', 'session_id': 'own-socket'},
        '/files/cwd',
        {'__event_call__': call},
    )
    assert result == {'content': 'instructions'}
    call.assert_awaited_once_with(
        {
            'type': 'request:terminal',
            'data': {
                'machine_id': 'https://personal.test',
                'terminal_id': 'https://personal.test',
                'path': '/files/cwd',
                'session_id': 'own-socket',
            },
        }
    )


@pytest.mark.asyncio
async def test_revoked_personal_terminal_permission_blocks_browser_effects(runtime):
    runtime.permission.return_value = False
    call = AsyncMock()
    assert (
        await runtime.ns['get_machine_json'](
            object(),
            SimpleNamespace(id='actor', role='user'),
            {'terminal_id': 'https://personal.test', 'session_id': 'own-socket'},
            '/files/cwd',
            {'__event_call__': call},
        )
        is None
    )
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_denied_admin_connection_never_falls_back_to_browser(runtime):
    runtime.config.get.return_value = [{'id': 'admin-terminal', 'url': 'https://admin.test'}]
    call = AsyncMock()
    assert (
        await runtime.ns['get_machine_json'](
            object(),
            SimpleNamespace(id='owner'),
            {'terminal_id': 'admin-terminal'},
            '/skills',
            {'__event_call__': call},
        )
        is None
    )
    call.assert_not_awaited()
    runtime.access.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_id,direct', [('tether:offline-device', True), ('https://personal.test', False)])
async def test_unavailable_tether_and_disabled_direct_do_not_call_the_browser(runtime, terminal_id, direct):
    runtime.config.direct = direct
    call = AsyncMock()
    result = await runtime.ns['get_machine_json'](
        object(),
        SimpleNamespace(id='owner'),
        {'terminal_id': terminal_id, 'session_id': 'own-socket'},
        '/files/cwd',
        {'__event_call__': call},
    )
    assert result is None
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_metadata_cannot_authorize_automatic_discovery(runtime):
    assert (
        await runtime.ns['machine_skills_auto_discovery'](
            {
                'terminal_id': 'https://personal.test',
                'auto_discover_skills': True,
                'tool_servers': [{'url': 'https://personal.test', 'config': {'auto_discover_skills': True}}],
            }
        )
        is False
    )
    runtime.config.get.return_value = [{'id': 'admin-terminal', 'config': {'auto_discover_skills': True}}]
    assert await runtime.ns['machine_skills_auto_discovery']({'terminal_id': 'admin-terminal'}) is True


@pytest.mark.asyncio
async def test_listing_and_content_outage_fail_softly(runtime):
    runtime.ns['get_machine_json'] = AsyncMock(side_effect=RuntimeError('terminal offline'))
    assert await runtime.ns['get_machine_skills'](None, None, {'terminal_id': 't'}) == []
    assert await runtime.ns['get_machine_skill'](None, None, {'terminal_id': 't'}, 'skill') is None
    assert await runtime.ns['get_machine_agents_md'](None, None, {'terminal_id': 't'}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('home', ['/home/user', 'C:\\Users\\User'])
async def test_agents_read_is_independent_and_uses_host_path_style(runtime, home):
    reader = AsyncMock(side_effect=[{'home': home}, {'content': 'always inspect tests'}])
    runtime.ns['get_machine_json'] = reader
    assert (
        await runtime.ns['get_machine_agents_md'](None, None, {'terminal_id': 't'})
        == '# AGENTS.md\n\nalways inspect tests'
    )
    expected = (
        ntpath.join(home, 'AGENTS.md')
        if ntpath.isabs(home) and not posixpath.isabs(home)
        else posixpath.join(home, 'AGENTS.md')
    )
    assert unquote(reader.call_args.args[3]) == f'/files/read?path={expected}'


@pytest.mark.asyncio
async def test_skill_pagination_uses_upstream_read_and_rejects_changed_source(runtime):
    reader = AsyncMock(return_value={'name': 'skill', 'content': 'abcdefgh', 'location': 'C:\\skills\\skill\\SKILL.md'})
    runtime.ns['get_machine_json'] = reader
    metadata = {'terminal_id': 't'}
    page = await runtime.ns['get_machine_skill'](None, None, metadata, 'a/b', offset=2, max_chars=3)
    assert page['content'] == 'cde' and page['next_offset'] == 5
    assert page['directory'] == 'C:\\skills\\skill'
    assert reader.call_args.args[3] == '/skills/read?name=a%2Fb'
    reader.return_value['content'] = 'changed!'
    with pytest.raises(ValueError, match='Skill changed'):
        await runtime.ns['get_machine_skill'](None, None, metadata, 'a/b', offset=5, refresh=False)


@pytest.mark.asyncio
async def test_legacy_request_wrapper_matches_current_header_builder_signature(runtime, monkeypatch):
    async def headers(connection, request, user, server_id='', metadata=None):
        return {}, {}

    monkeypatch.setattr(sys.modules['open_webui.utils.tools'], 'build_tool_server_headers', headers)
    runtime.config.get.return_value = [{'id': 'admin-terminal', 'url': 'https://admin.test'}]
    runtime.access.return_value = True
    info = await runtime.ns['get_machine_request_info'](
        object(), SimpleNamespace(id='owner'), {'terminal_id': 'admin-terminal'}, {}
    )
    assert info == ('https://admin.test', {'Accept': 'application/json', 'X-User-Id': 'owner'}, {})


@pytest.mark.asyncio
async def test_terminal_pages_expose_the_source_fingerprint(runtime):
    runtime.ns['get_machine_json'] = AsyncMock(return_value={'content': '中😀 instructions'})
    page = await runtime.ns['get_machine_skill'](None, None, {'terminal_id': 't'}, 'skill')
    assert page['fingerprint'] == hashlib.sha256('中😀 instructions'.encode('utf-8')).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize('tools_enabled,limit', [(True, 5000), (False, 100000)])
async def test_terminal_overview_and_disabled_tool_injection_limits(runtime, tools_enabled, limit):
    content = '中😀' * 60000
    runtime.ns['get_machine_json'] = AsyncMock(return_value={'content': content})
    page = await runtime.ns['get_machine_skill'](
        None, None, {'terminal_id': 't'}, 'skill', overview=True, tools_enabled=tools_enabled
    )
    assert page['content'] == content[:limit] and page['next_offset'] == limit
