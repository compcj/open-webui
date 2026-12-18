"""Persist native agent output and approvals using WebUI chat messages."""

import asyncio
import copy
import json
import time
from uuid import uuid4

from open_webui.models.chats import Chats
from open_webui.socket.main import get_event_emitter
from open_webui.runs import clear_response_stream, save_response_stream
from open_webui.utils.auth import create_token
from open_webui.utils.misc import sanitize_data_for_db
from open_webui.utils.redis import get_redis_client
from open_webui.utils.tool_permissions import requires_tool_approval
from redis.asyncio import Redis

from .session import content_digest


class Output:
    """Use WebUI's persisted output cards; each item keeps the provider's own event in provider_data."""

    def __init__(self, metadata, user, check_connection, form_data):
        self.metadata, self.user = metadata, user
        self.form_data = form_data
        self.check_connection = check_connection
        self.items = []
        self.state = {}
        self.native_auto = False
        self.unattended_review = asyncio.Event()
        self.content = ''
        self.usage = None
        self.emitter = None
        self.last_flush = 0
        self.last_save = 0
        self.redis: Redis | None = get_redis_client(async_mode=True)
        self.lock = asyncio.Lock()
        # Set by agents that take messages while they work.
        self.steer = None

    async def flush(self, done=False, force=False, persist=False, error=None):
        if not force and not done and time.monotonic() - self.last_flush < 0.05:
            return
        if persist or done:
            # Approval cards must exist in the DB before users can answer them.
            await self.save(done=done)
            await clear_response_stream(self.redis, self.metadata.get('run_id'))
        if self.emitter is None:
            self.emitter = await get_event_emitter(self.metadata, update_db=False)
        await self.emitter(
            {
                'type': 'chat:completion',
                'data': {
                    'content': self.content,
                    'output': copy.deepcopy(self.items),
                    'done': done,
                    'usage': self.usage,
                    **({'error': error} if error else {}),
                },
            }
        )
        self.last_flush = time.monotonic()
        if not (persist or done) and time.monotonic() - self.last_save >= 1:
            await save_response_stream(
                self.redis,
                self.metadata.get('run_id'),
                self.metadata['chat_id'],
                self.metadata['message_id'],
                sanitize_data_for_db(self.items),
            )
            self.last_save = time.monotonic()

    async def save(self, done=False):
        async with self.lock:
            async with Chats.edit_message_output(self.metadata['chat_id'], self.metadata['message_id']) as message:
                if message is None:
                    raise ValueError('Agent chat message no longer exists')
                execution = (message.get('meta') or {}).get('agent_execution') or {}
                if execution.get('task_id') != self.metadata['task_id'] or execution.get('stop_recovering'):
                    raise ValueError('Agent output no longer owns this reply')
                # Approval responses arrive through another request/worker. Never overwrite them.
                resolutions = {
                    i.get('call_id'): i.get('agent_resolution')
                    for i in message.get('output', [])
                    if i.get('agent_resolution')
                }
                for item in self.items:
                    if item.get('call_id') in resolutions:
                        item['agent_resolution'] = resolutions[item['call_id']]
                message.update(content=self.content, output=copy.deepcopy(self.items), done=done)
                if self.usage is not None:
                    message['usage'] = self.usage
                meta = dict(message.get('meta') or {})
                meta['model_name'] = f'{self.state["provider"]}/{self.state["model"]}'
                if done:
                    self.state['checkpoint_digest'] = content_digest(sanitize_data_for_db([self.content, self.items]))
                meta['agent'] = create_token(
                    {'typ': 'agent_session', 'user': self.user.id, 'chat': self.metadata['chat_id'], **self.state}
                )
                if done:
                    meta['response_ended_at'] = time.time()
                message['meta'] = meta
            self.last_save = time.monotonic()

    def can_steer(self):
        """Only a provider with live steering enabled may consume a queued text message."""
        return self.steer is not None and not any(item.get('status') == 'pending' for item in self.items)

    async def text(self, text, reasoning=False):
        kind = 'reasoning' if reasoning else 'message'
        if not self.items or self.items[-1]['type'] != kind:
            if not reasoning and self.content:
                self.content += '\n\n'
            self.items.append(
                {
                    'id': uuid4().hex,
                    'type': kind,
                    'role': 'assistant',
                    'status': 'in_progress',
                    'content': [{'type': 'reasoning_text' if reasoning else 'output_text', 'text': ''}],
                }
            )
        self.items[-1]['content'][0]['text'] += text
        if not reasoning:
            self.content += text
        await self.flush()

    async def tool(self, call_id, name, arguments, provider_data=None, result=None, done=False):
        item = next((i for i in self.items if i.get('call_id') == call_id and i['type'] == 'function_call'), None)
        if item is None:
            item = {'type': 'function_call', 'id': call_id, 'call_id': call_id}
            self.items.append(item)
        item.update(
            name=name,
            arguments=json.dumps(arguments),
            status='completed' if done else 'in_progress',
            provider_data=provider_data,
        )
        if done:
            self.items[:] = [
                i for i in self.items if not (i['type'] == 'function_call_output' and i.get('call_id') == call_id)
            ]
            self.items.append(
                {
                    'type': 'function_call_output',
                    'id': f'out_{call_id}',
                    'call_id': call_id,
                    'output': [
                        {'type': 'input_text', 'text': result if isinstance(result, str) else json.dumps(result)}
                    ],
                    'status': 'completed',
                }
            )
        await self.flush(force=True)

    async def run_unattended(self, provider):
        """MCP requests arrive on separate tasks. Stop the provider even if it ignores a rejected tool."""
        running = asyncio.create_task(provider)
        review = asyncio.create_task(self.unattended_review.wait())
        try:
            await asyncio.wait((running, review), return_when=asyncio.FIRST_COMPLETED)
            if self.unattended_review.is_set():
                raise ValueError('Unattended automation requires interactive Agent tool approval.')
            await running
        finally:
            for task in (running, review):
                if not task.done():
                    task.cancel()
            await asyncio.gather(running, review, return_exceptions=True)

    async def approve(self, name, arguments, provider_data, timeout=None, *, require_review=False):
        call_id = f'approval_{uuid4().hex}'
        item = {
            'type': 'function_call',
            'id': call_id,
            'call_id': call_id,
            'name': name,
            'arguments': json.dumps(arguments),
            'status': 'pending',
            'provider_data': provider_data,
        }
        resolution = None
        # Questions need an answer even when tool execution has Full access.
        if (
            not require_review
            and name != 'ask_user'
            and not self.native_auto
            and not await requires_tool_approval(
                self.form_data,
                self.metadata,
                item,
                {
                    'type': 'agent',
                    'tool_id': f'agent:{self.state["provider"]}:{name}',
                    'spec': {
                        'name': name,
                        'description': f'Native {self.state["provider"]} agent tool in {self.state["cwd"]}',
                    },
                },
                arguments,
            )
        ):
            resolution = {'action': 'approve'}
        if resolution is None and self.metadata.get('automation_id'):
            if require_review:
                # The MCP bridge returns a JSON-RPC rejection. Wake the owning Agent turn as well.
                self.unattended_review.set()
                return {'action': 'reject'}
            reason = 'user input' if name == 'ask_user' else 'tool approval'
            raise ValueError(f'Unattended automation requires interactive Agent {reason}.')
        self.items.append(item)
        pending = resolution is None
        if resolution is None:
            await self.flush(force=True, persist=True)
        deadline = time.monotonic() + timeout if timeout is not None else None
        # Persisted resolutions work across workers and survive browser refreshes.
        while True:
            self.check_connection()
            if resolution is None:
                saved_output = await Chats.get_agent_approval_output(
                    self.metadata['chat_id'], self.metadata['message_id'], self.metadata['task_id']
                )
                if saved_output is None:
                    raise ValueError('Agent approval is no longer active')
                saved = next((i for i in saved_output if i.get('call_id') == call_id), {})
                resolution = saved.get('agent_resolution')
            if not resolution and deadline is not None and time.monotonic() >= deadline:
                resolution = {'action': 'reject', 'timed_out': True}
            if resolution:
                item['agent_resolution'] = resolution
                item['status'] = 'rejected' if resolution['action'] == 'reject' else 'completed'
                self.items.append(
                    {
                        'type': 'function_call_output',
                        'id': f'out_{call_id}',
                        'call_id': call_id,
                        'output': [{'type': 'input_text', 'text': json.dumps(resolution)}],
                        'status': 'completed',
                    }
                )
                await self.flush(force=True, persist=pending)
                return resolution
            await asyncio.sleep(0.5)
