"""Open WebUI's tools as MCP servers, over Streamable HTTP.

`/api/v1/mcp` is one server with every tool a chat would get: the built-in tools the user and model allow,
plus workspace tools, OpenAPI tool servers and MCP connectors, named as chats name them. With `?turn=`, it
serves the tools of that running agent turn (utils/agents/runner.py) in its chat. Without it, the built-ins
that need no chat and every MCP connector the user can use. `/api/v1/mcp/{server_id}` serves one connector
under its own tool names.

Agents on a machine reach both through the machine's tunnel (utils/machines/tunnel.py). Both are stateless:
every message builds the tools, answers and disconnects, and replies are plain JSON.
"""

import asyncio
import json
import logging
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from mcp.types import LATEST_PROTOCOL_VERSION
from mcp.types.version import SUPPORTED_PROTOCOL_VERSIONS

from open_webui.env import VERSION
from open_webui.models.config import Config
from open_webui.socket.main import get_event_call, get_event_emitter
from open_webui.utils.auth import get_verified_user
from open_webui.utils.machines import machine_id_of
from open_webui.utils.oauth import get_system_oauth_token
from open_webui.utils.tools import connect_mcp_server, get_builtin_tools, get_tools

log = logging.getLogger(__name__)

router = APIRouter()

# Agents already have these, or they only work inside a chat's own turn loop.
AGENT_TOOLS = {
    'ask_user',
    'execute_code',
    'run_program',
    'display_file',
    'write_todos',
    'timer',
    'view_skill',
    'read_skill_file',
    'grep_skill_files',
}

# Turn id -> what a running agent turn shares with its tools (utils/agents/runner.py).
turns = {}


def tool_name(server_id, name):
    # As chats name a connector's tools (utils/middleware.py).
    return re.sub(r'[^a-zA-Z0-9_-]', '_', f'{server_id}_{name}')


def unavailable(server_id, result):
    if isinstance(result, HTTPException) and result.status_code == 401:
        return f'Sign in to {server_id} in Open WebUI first, then try again.'
    if result is None:
        return f'{server_id} is not an MCP connector you can use.'
    return f'{server_id} is unavailable.'


async def connect(request, server_id, user):
    try:
        return await connect_mcp_server(request, server_id, user, {})
    except Exception as e:
        return e


async def read_message(request):
    """The JSON-RPC request to answer, or the response to send instead."""
    try:
        message = await request.json()
    except ValueError:
        return None, JSONResponse({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}})
    if not isinstance(message, dict) or (message.get('params') is not None and not isinstance(message['params'], dict)):
        return None, Response(status_code=400)
    if not isinstance(message.get('method'), str) or 'id' not in message:
        # Notifications and replies to us need no answer.
        return None, Response(status_code=202)
    return message, None


def reply(message, result):
    return JSONResponse({'jsonrpc': '2.0', 'id': message['id'], 'result': result})


def error(message, code, text):
    return JSONResponse({'jsonrpc': '2.0', 'id': message['id'], 'error': {'code': code, 'message': text}})


def initialize(message):
    version = (message.get('params') or {}).get('protocolVersion')
    return reply(
        message,
        {
            'protocolVersion': version if version in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION,
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'open-webui', 'version': VERSION},
        },
    )


async def build_tools(request, user, turn):
    """The tools a chat would get, as a chat's tool dict, and the MCP clients to disconnect afterwards."""
    if turn:
        # The bridge uses WebUI review independently of provider-native Auto.
        metadata = {
            **turn['metadata'],
            'params': {
                'tool_approval_mode': 'ask',
                **(turn['metadata'].get('params') or {}),
                'function_calling': 'native',
            },
        }
        model = turn['model']
        tool_ids = metadata.get('tool_ids') or []
        event_emitter = await get_event_emitter(metadata, update_db=False)
        event_call = await get_event_call(metadata)
    else:
        metadata, model = {}, {}
        tool_ids = [
            f'server:mcp:{connection["info"]["id"]}'
            for connection in await Config.get('tool_server.connections', [])
            if connection.get('type') == 'mcp' and (connection.get('info') or {}).get('id')
        ]

        async def event_emitter(*_):
            return None

        event_call = event_emitter

    extra_params = {
        '__event_emitter__': event_emitter,
        '__event_call__': event_call,
        '__user__': user.model_dump(),
        '__metadata__': metadata,
        '__oauth_token__': await get_system_oauth_token(request, user),
        '__request__': request,
        '__model__': model,
        '__chat_id__': metadata.get('chat_id'),
        '__message_id__': metadata.get('message_id'),
    }
    server_ids = [tool_id.removeprefix('server:mcp:') for tool_id in tool_ids if tool_id.startswith('server:mcp:')]
    other_ids = [tool_id for tool_id in tool_ids if not tool_id.startswith('server:mcp:')]

    tools = await get_tools(request, other_ids, user, extra_params) if other_ids else {}
    clients = []
    for server_id, result in zip(
        server_ids, await asyncio.gather(*(connect(request, server_id, user) for server_id in server_ids))
    ):
        if not isinstance(result, tuple):
            # One connector failing leaves the other tools usable, as in chats.
            log.warning(unavailable(server_id, result))
            continue
        client, specs = result
        clients.append(client)
        for spec in specs:

            def make_call(client, function_name):
                async def call(**kwargs):
                    return await client.call_tool(function_name, function_args=kwargs)

                return call

            name = tool_name(server_id, spec['name'])
            tools[name] = {
                'spec': {**spec, 'name': name},
                'callable': make_call(client, spec['name']),
                'type': 'mcp',
                'tool_id': f'server:mcp:{server_id}',
                'client': client,
            }
    for name, tool in (await get_builtin_tools(request, extra_params, metadata.get('features') or {}, model)).items():
        if name not in tools and name not in AGENT_TOOLS:
            tools[name] = tool
    return {**metadata, 'tools': tools}, extra_params, clients


async def authorize_turn(turn, user, request):
    if turn is None:
        if not await Config.get('mcp.enable', False):
            raise HTTPException(403, 'MCP server disabled')
        return None
    context = turns.get(turn)
    tunnel = getattr(request.state, 'tunnel', None) or {}
    if not context or context['user_id'] != user.id or not tunnel.get('id') or tunnel['id'] != context['tunnel']:
        raise HTTPException(403, 'Agent turn unavailable')
    if not tunnel.get('machine_id') or tunnel['machine_id'] != machine_id_of(context['metadata']):
        raise HTTPException(403, 'Agent machine unavailable')
    await context['transport'].authorize_input()
    from open_webui.models.chats import Chats

    meta = context['metadata']
    execution = await Chats.get_agent_execution(meta['chat_id'], meta['message_id']) or {}
    if (
        execution.get('user_id') != user.id
        or execution.get('task_id') != meta['task_id']
        or execution.get('state') != 'running'
        or execution.get('stop_requested')
        or execution.get('stop_recovering')
        or turns.get(turn) is not context
    ):
        raise HTTPException(403, 'Agent turn unavailable')
    return context


@router.get('')
@router.get('/{server_id}')
async def open_stream(request: Request, turn: str | None = None, user=Depends(get_verified_user)):
    await authorize_turn(None if request.path_params.get('server_id') else turn, user, request)
    # A stateless server has nothing to push, which the spec answers with 405.
    return Response(status_code=405, headers={'Allow': 'POST'})


@router.post('')
async def handle_tools(request: Request, turn: str | None = None, user=Depends(get_verified_user)):
    context = await authorize_turn(turn, user, request)
    message, response = await read_message(request)
    if response:
        return response
    method, params = message['method'], message.get('params') or {}
    if method == 'initialize':
        return initialize(message)
    if method == 'ping':
        return reply(message, {})
    if method not in ('tools/list', 'tools/call'):
        return error(message, -32601, f'Method not found: {method}')

    if context is None or method != 'tools/call':
        return await dispatch(request, user, message, context, turn)

    # Scope request ids to this single, unguessable turn. A lost HTTP response or
    # concurrent retry must neither execute a second time nor approve different input.
    request_id = message['id']
    if type(request_id) not in (str, int):
        return error(message, -32600, 'Invalid request id')
    calls = context['calls']
    fingerprint = json.dumps(params, sort_keys=True)
    if request_id in calls:
        original, task = calls[request_id]
        if original != fingerprint:
            return error(message, -32600, 'Request id reused with different input')
    else:
        task = asyncio.create_task(dispatch(request, user, message, context, turn))
        context['active'].add(task)
        task.add_done_callback(context['active'].discard)
        calls[request_id] = (fingerprint, task)
    return await asyncio.shield(task)


async def dispatch(request, user, message, context, turn):
    method, params = message['method'], message.get('params') or {}
    metadata, extra_params, clients = await build_tools(request, user, context)
    try:
        tools = metadata['tools']
        if method == 'tools/list':
            return reply(
                message,
                {
                    'tools': [
                        {
                            'name': name,
                            'description': tool['spec'].get('description') or '',
                            'inputSchema': tool['spec'].get('parameters') or {'type': 'object', 'properties': {}},
                        }
                        for name, tool in tools.items()
                    ]
                },
            )
        from open_webui.utils.middleware import (
            ToolApprovalRequired,
            _is_tool_result_error,
            execute_tool_call,
            process_tool_result,
        )

        name = params.get('name') or ''
        if name not in tools:
            return error(message, -32602, f'Unknown tool: {name}')
        arguments = params.get('arguments') or {}
        if not isinstance(arguments, dict):
            return error(message, -32602, 'Invalid arguments')
        call_id = f'call_{uuid4().hex[:24]}'
        tool_call = {
            'id': call_id,
            'call_id': call_id,
            'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(arguments)},
        }
        form_data = context['output'].form_data if context else {'messages': []}
        try:
            await authorize_turn(turn, user, request)
            _, result, _, tool_type, direct = await execute_tool_call(
                form_data, metadata, extra_params['__event_call__'], tool_call
            )
        except ToolApprovalRequired:
            if not context:
                return error(message, -32001, 'Approval required')
            resolution = await context['output'].approve(
                name, arguments, {'type': 'mcp', 'id': call_id}, require_review=True
            )
            if resolution.get('action') != 'approve':
                return error(message, -32001, 'Tool call rejected')
            await authorize_turn(turn, user, request)
            # Re-resolve live grants and require the original approval fingerprint.
            metadata, extra_params, fresh = await build_tools(request, user, context)
            clients.extend(fresh)
            if name not in metadata['tools']:
                return error(message, -32001, 'Tool no longer available')
            await authorize_turn(turn, user, request)
            tool_call.update(approved=True, status='in_progress')
            try:
                _, result, _, tool_type, direct = await execute_tool_call(
                    form_data, metadata, extra_params['__event_call__'], tool_call
                )
            except ToolApprovalRequired:
                return error(message, -32001, 'Tool changed during approval')
        result, _, _ = await process_tool_result(request, name, result, tool_type, direct, metadata, user)
        # The executor reports a failure as its result rather than in the call's status. Classify
        # the processed content, as a chat does, so wrapped (result, headers) failures count too.
        failed = tool_call.get('status') == 'failed' or _is_tool_result_error(result)
        return reply(
            message,
            {
                'content': [{'type': 'text', 'text': result if isinstance(result, str) else json.dumps(result)}],
                'isError': failed,
            },
        )
    finally:
        for client in clients:
            await client.disconnect()


@router.post('/{server_id}')
async def handle_server(request: Request, server_id: str, user=Depends(get_verified_user)):
    await authorize_turn(None, user, request)
    message, response = await read_message(request)
    if response:
        return response
    method, params = message['method'], message.get('params') or {}
    if method == 'initialize':
        return initialize(message)
    if method == 'ping':
        return reply(message, {})
    if method not in ('tools/list', 'tools/call'):
        return error(message, -32601, f'Method not found: {method}')

    result = await connect(request, server_id, user)
    if not isinstance(result, tuple):
        return error(message, -32001, unavailable(server_id, result))
    client, specs = result
    try:
        names = {spec['name'] for spec in specs}
        if method == 'tools/list':
            return reply(message, {'tools': [client.tool_definitions[name] for name in names]})
        if params.get('name') not in names:
            return error(message, -32602, f'Unknown tool: {params.get("name")}')
        try:
            return reply(message, await client.call_tool_raw(params['name'], params.get('arguments') or {}))
        except Exception as e:
            log.warning(f'MCP tool call through {server_id} failed: {e}')
            return reply(message, {'content': [{'type': 'text', 'text': str(e)}], 'isError': True})
    finally:
        await client.disconnect()
