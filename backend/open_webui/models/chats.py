"""Chat models, forms, and database operations."""

from __future__ import annotations

import copy
import hashlib
from contextlib import asynccontextmanager
from copy import deepcopy
import logging
import os
import re
import time
import uuid
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import HTTPException

# local imports
from open_webui.models.chat_views import ChatViewState
from open_webui.models.notifications import emit_changes
from open_webui.env import ENABLE_ADMIN_CHAT_ACCESS
from open_webui.models.comments import delete_resource_comments
from open_webui.internal.db import Base, JSONField, get_async_db, get_async_db_context, strip_nul_from_json
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.automations import AutomationRun
from open_webui.models.chat_messages import (
    AGENT_OUTPUT_INCOMPLETE_ERROR,
    ChatMessage,
    ChatMessages,
    UNCONFIRMED_AGENT_STATES,
    strip_agent_output_journal,
)
from open_webui.models.chat_context_checkpoints import ChatContextCheckpoint, read_snapshot_in_session
from open_webui.models.chat_tool_results import ChatToolResult, ChatToolResultContext
from open_webui.models.chat_tool_result_selections import ChatToolResultSelection
from open_webui.models.folders import Folders
from open_webui.models.tags import Tags, delete_resource_tags, get_tag_id, resource_tag_filter
from open_webui.runs import has_active_runs
from open_webui.utils.chat_context_copy import copy_chat_without_context_state
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.misc import get_output_text, sanitize_data_for_db, sanitize_text_for_db
from open_webui.utils.session_records import has_pending_tool_approval
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ColumnElement,
    ForeignKey,
    Index,
    Row,
    String,
    Text,
    UniqueConstraint,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import case
from sqlalchemy.sql.expression import bindparam

log = logging.getLogger(__name__)
ACTIVE_CHAT_GAP_SECONDS = 30 * 60
# Filter token for chats without a folder status. The status itself is stored and returned as null;
# only query strings, which can't carry null, need a name for it.
NO_FOLDER_STATUS = 'none'
# Priorities are fixed, most urgent first. A chat without one stores nothing; 'none' is only
# the filter token for that, like NO_FOLDER_STATUS.
FOLDER_PRIORITIES = ('urgent', 'high', 'medium', 'low')
NO_FOLDER_PRIORITY = 'none'
AUTOMATION_LINK_FIELDS = {'automation_id', 'automation_chat_id'}


def _with_automation_link(chat: dict, automation_id: str | None = None) -> dict:
    """A client chat blob cannot establish the server's run relationship."""
    if not isinstance(chat.get('meta'), dict) and not automation_id:
        return chat
    original = chat.get('meta') if isinstance(chat.get('meta'), dict) else {}
    meta = {k: v for k, v in original.items() if k not in AUTOMATION_LINK_FIELDS}
    if automation_id:
        meta['automation_id'] = automation_id
    return {**chat, 'meta': meta}


def _as_seconds(value):
    # Older rows may hold numbers as strings; chats set before tracking have none.
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def folder_status_since(meta: dict, status: str | None):
    """When the chat would have entered `status` had all its time there been one stretch.

    Earlier stretches in the same status count, so moving away and back doesn't reset it.
    """
    started = _as_seconds(meta.get('folder_status_at'))
    if status is None or started is None:
        return None
    return started - (_as_seconds((meta.get('folder_status_durations') or {}).get(status)) or 0)


CHAT_SEARCH_FILTER_PREFIXES = ('tag:', 'folder:', 'pinned:', 'archived:', 'shared:')


def _agent_output_limit(name: str, default: int) -> int:
    try:
        limit = int(os.getenv(name, default))
    except ValueError:
        limit = 0
    if limit < 1:
        raise ValueError(f'{name} must be a positive integer')
    return limit


AGENT_NATIVE_OUTPUT_MAX_BYTES = _agent_output_limit('AGENT_NATIVE_OUTPUT_MAX_BYTES', 64 * 1024 * 1024)
AGENT_NATIVE_OUTPUT_MAX_EVENTS = _agent_output_limit('AGENT_NATIVE_OUTPUT_MAX_EVENTS', 65_536)
# One frame can be retained above the normal limit, bounded by the carrier.
AGENT_NATIVE_OUTPUT_RESERVE_BYTES = 20 * 1024 * 1024
AGENT_STOP_ATTEMPT_TTL_SECONDS = 60


def chat_search_content_query(text: str) -> str:
    words = sanitize_text_for_db(text).lower().strip().split()
    return ' '.join(word for word in words if not word.startswith(CHAT_SEARCH_FILTER_PREFIXES)).strip()


def chat_search_terms(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'[a-z0-9]+', text.lower())))[:12]


def chat_message_list(chat: dict) -> list:
    if not isinstance(chat, dict):
        return []
    history = chat.get('history')
    messages = history.get('messages') if isinstance(history, dict) else None
    if not isinstance(messages, (dict, list)) or not messages:
        messages = chat.get('messages')
    if isinstance(messages, dict):
        return list(messages.values())
    return messages if isinstance(messages, list) else []


def chat_search_snippet(chat: dict, search_text: str, max_length: int = 200) -> str | None:
    search_text = chat_search_content_query(search_text)
    if not search_text:
        return None

    messages = chat_message_list(chat)

    needles = list(dict.fromkeys([search_text, *chat_search_terms(search_text)]))
    for needle in needles:
        for message in messages:
            if not isinstance(message, dict):
                continue

            content = message.get('content')
            if not isinstance(content, str):
                continue

            index = content.lower().find(needle)
            if index == -1:
                continue

            start = max(index - max_length // 2, 0)
            end = min(start + max_length, len(content))
            if index + len(needle) > end:
                end = min(index + len(needle), len(content))
                start = max(end - max_length, 0)

            snippet = ' '.join(content[start:end].split())
            return f'{"..." if start else ""}{snippet}{"..." if end < len(content) else ""}'

    return None


def chat_search_message_content_match_sql(dialect_name: str, key: str) -> str:
    if dialect_name == 'sqlite':
        content = "json_extract(message.content, '$')"
    elif dialect_name == 'postgresql':
        content = "CASE WHEN json_typeof(message.content) = 'string' THEN message.content #>> '{}' END"
    else:
        raise NotImplementedError(f'Unsupported dialect: {dialect_name}')

    return f"""
    EXISTS (
        SELECT 1
        FROM chat_message AS message
        WHERE message.chat_id = Chat.id
        AND LOWER({content}) LIKE '%' || :{key} || '%'
    )
    """


def folder_priority_rank():
    """Higher is more urgent, so descending puts Urgent first; no priority ranks lowest."""
    return case(
        {'urgent': 4, 'high': 3, 'medium': 2, 'low': 1},
        value=Chat.meta['folder_priority'].as_string(),
        else_=0,
    )


def chat_list_order(sort_by: str = 'updated_at', sort_dir: str = 'desc', user_id: str | None = None):
    if sort_by == 'priority':
        rank = folder_priority_rank()
        return (rank.asc() if sort_dir == 'asc' else rank.desc()), Chat.updated_at.desc(), Chat.id
    if sort_by != 'unread_updated_at':
        sort_column = {'title': Chat.title, 'created_at': Chat.created_at}.get(sort_by, Chat.updated_at)
        order_clause = sort_column.asc() if sort_dir == 'asc' else sort_column.desc()
        return order_clause, Chat.id

    unfinished_assistant = (
        select(ChatMessage.id)
        .where(ChatMessage.chat_id == Chat.id)
        .where(ChatMessage.role == 'assistant')
        .where(ChatMessage.done.is_(False))
        .exists()
    )
    conditions = [Chat.updated_at > func.coalesce(Chat.last_read_at, 0), ~unfinished_assistant]
    if user_id is not None:
        conditions.append(Chat.user_id == user_id)

    unread = case(
        (and_(*conditions), 1),
        else_=0,
    )
    return unread.desc(), Chat.updated_at.desc(), Chat.id


class Chat(Base):  # database table mapping for chat entity
    __tablename__ = 'chat'

    id = Column(String, primary_key=True, unique=True)
    user_id = Column(String, index=True)  # owner user id
    title = Column(Text)  # user-visible conversation title
    chat = Column(JSON)

    created_at = Column(BigInteger, index=True)  # conversation creation timestamp
    updated_at = Column(BigInteger, index=True)  # conversation modification timestamp

    share_id = Column(Text, unique=True, nullable=True)  # public share link token
    archived = Column(Boolean, default=False)  # hidden from main chat list
    pinned = Column(Boolean, default=False, nullable=True)

    meta = Column(JSON, server_default='{}')
    variables = Column(JSON, nullable=True)
    folder_id = Column(Text, nullable=True)
    # The task this chat was started from, if any.
    task_id = Column(Text, nullable=True)

    todos = Column(JSON, nullable=True)
    summary = Column(Text, nullable=True)
    current_message_id = Column(Text, nullable=True)

    last_read_at = Column(BigInteger, nullable=True)
    timer_at = Column(BigInteger, nullable=True)  # ns due time, set while a timer chat is pending or running

    __table_args__ = (
        # Performance indexes for common queries
        Index('folder_id_idx', 'folder_id'),
        Index('ix_chat_task_id', 'task_id'),
        Index('user_id_pinned_idx', 'user_id', 'pinned'),
        Index('user_id_archived_idx', 'user_id', 'archived'),
        Index('updated_at_user_id_idx', 'updated_at', 'user_id'),
        Index('folder_id_user_id_idx', 'folder_id', 'user_id'),
        Index('user_id_updated_at_id_idx', 'user_id', updated_at.desc(), 'id'),
        Index(
            'timer_at_idx',
            'timer_at',
            sqlite_where=text('timer_at IS NOT NULL'),
            postgresql_where=text('timer_at IS NOT NULL'),
        ),
        # timer_at key column turns the IS NOT NULL into a seek, so this beats the plain user_id indexes
        Index(
            'user_id_timer_at_idx',
            'user_id',
            'timer_at',
            sqlite_where=text('timer_at IS NOT NULL'),
            postgresql_where=text('timer_at IS NOT NULL'),
        ),
        # covering index: lets SQLite serve count_unread_by_folder_ids without reading chat rows
        Index('user_id_folder_unread_idx', 'user_id', 'folder_id', 'archived', 'updated_at', 'last_read_at', 'id'),
    )


class ChatModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)  # allows ORM model binding
    id: str
    user_id: str
    title: str
    chat: dict

    created_at: int  # timestamp in epoch
    updated_at: int  # timestamp in epoch

    share_id: str | None = None
    archived: bool = False
    pinned: bool | None = False

    meta: dict = {}
    variables: dict = {}
    folder_id: str | None = None
    task_id: str | None = None

    todos: list | None = None
    summary: str | None = None
    current_message_id: str | None = None

    last_read_at: int | None = None
    timer_at: int | None = None

    @field_validator('variables', mode='before')
    @classmethod
    def normalize_variables(cls, value):
        return value if isinstance(value, dict) else {}


class ChatFile(Base):
    __tablename__ = 'chat_file'

    id = Column(Text, unique=True, primary_key=True)
    user_id = Column(Text, nullable=False)

    chat_id = Column(Text, ForeignKey('chat.id', ondelete='CASCADE'), nullable=False)
    message_id = Column(Text, nullable=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)

    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)

    __table_args__ = (UniqueConstraint('chat_id', 'file_id', name='uq_chat_file_chat_file'),)


class ChatFileModel(BaseModel):
    id: str
    user_id: str

    chat_id: str
    message_id: str | None = None
    file_id: str

    created_at: int
    updated_at: int

    model_config = ConfigDict(from_attributes=True)


# Forms


class ChatForm(BaseModel):
    chat: dict
    variables: dict | None = None
    folder_id: str | None = None
    task_id: str | None = None


class ChatImportForm(ChatForm):
    meta: dict | None = {}
    pinned: bool | None = False
    archived: bool | None = False
    current_message_id: str | None = None
    created_at: int | None = None
    updated_at: int | None = None


class ChatsImportForm(BaseModel):
    chats: list[ChatImportForm]


class ChatTitleForm(BaseModel):
    title: str


class ChatResponse(BaseModel):
    id: str
    user_id: str
    title: str
    chat: dict
    updated_at: int  # timestamp in epoch
    created_at: int  # timestamp in epoch
    share_id: str | None = None  # id of the chat to be shared
    archived: bool
    pinned: bool | None = False
    meta: dict = {}
    variables: dict = {}
    folder_id: str | None = None
    task_id: str | None = None

    todos: list | None = None
    summary: str | None = None
    current_message_id: str | None = None
    context_usage: dict | None = None

    @field_validator('variables', mode='before')
    @classmethod
    def normalize_variables(cls, value):
        return value if isinstance(value, dict) else {}


class ChatAccessResponse(ChatResponse):
    write_access: bool
    run_ids: list[str] | None = None
    task_ids: list[str] | None = None
    stream_sequences: dict[str, int] | None = None


class ChatTitleIdResponse(BaseModel):
    id: str
    title: str
    updated_at: int
    created_at: int
    last_read_at: int | None = None
    snippet: str | None = None
    active: bool = False
    pending_approval: bool = False
    archived: bool = False


class SharedChatResponse(BaseModel):
    id: str
    title: str
    share_id: str | None = None
    updated_at: int
    created_at: int


class ChatListResponse(BaseModel):
    items: list[ChatModel]
    total: int


class ChatUsageStatsResponse(BaseModel):
    id: str  # chat id

    models: dict = {}  # models used in the chat with their usage counts
    message_count: int  # number of messages in the chat

    history_models: dict = {}  # models used in the chat history with their usage counts
    history_message_count: int  # number of messages in the chat history
    history_user_message_count: int  # number of user messages in the chat history
    history_assistant_message_count: int  # number of assistant messages in the chat history

    average_response_time: float  # average response time of assistant messages in seconds
    average_user_message_content_length: float  # average length of user message contents
    average_assistant_message_content_length: float  # average length of assistant message contents

    tags: list[str] = []  # tags associated with the chat

    last_message_at: int  # timestamp of the last message
    updated_at: int
    created_at: int

    model_config = ConfigDict(extra='allow')


class ChatUsageStatsListResponse(BaseModel):
    items: list[ChatUsageStatsResponse]
    total: int
    model_config = ConfigDict(extra='allow')


class MessageStats(BaseModel):
    id: str
    role: str
    model: str | None = None
    content_length: int
    token_count: int | None = None
    timestamp: int | None = None
    rating: int | None = None  # Derived from message.annotation.rating
    tags: list[str] | None = None  # Derived from message.annotation.tags


class ChatHistoryStats(BaseModel):
    messages: dict[str, MessageStats]
    currentId: str | None = None


class ChatBody(BaseModel):
    history: ChatHistoryStats


class AggregateChatStats(BaseModel):
    average_response_time: float
    average_user_message_content_length: float
    average_assistant_message_content_length: float
    models: dict[str, int]
    message_count: int
    history_models: dict[str, int]
    history_message_count: int
    history_user_message_count: int
    history_assistant_message_count: int


class ChatStatsExport(BaseModel):
    id: str
    user_id: str
    created_at: int
    updated_at: int
    tags: list[str] = []
    stats: AggregateChatStats
    chat: ChatBody


class ChatTable:
    @asynccontextmanager
    async def _chat_transaction(self, id: str):
        # Own the transaction; callers may already have a read session.
        async with get_async_db() as session:
            if session.bind.dialect.name == 'sqlite':
                await session.execute(text('BEGIN IMMEDIATE'))
            chat = await session.get(Chat, id, with_for_update=True)
            yield session, chat
            await session.commit()

    @asynccontextmanager
    async def edit_message_output(self, chat_id: str, message_id: str):
        """Read and modify tool state under the chat lock."""
        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None:
                yield None
                return
            row = (
                await session.execute(
                    select(ChatMessage.__table__)
                    .where(ChatMessage.chat_id == chat_id, ChatMessage.id == f'{chat_id}-{message_id}')
                    .with_for_update()
                )
            ).first()
            if row is None:
                yield None
                return
            message = deepcopy(ChatMessages.to_message(row))
            if 'meta' in message:
                message['meta'] = strip_agent_output_journal(message['meta'], keep_retention_state=True)
            previous = deepcopy(message)
            yield message
            if message == previous:
                return
            message = self._clean_null_bytes(message)
            await ChatMessages.upsert_message(message_id, chat_id, row.user_id, message, db=session)

    def _clean_null_bytes(self, obj):
        """Recursively remove null bytes from strings in dict/list structures."""
        return sanitize_data_for_db(obj)

    async def bind_steering_task(self, chat_id, reply_id, actor_id, task_id, *, continuing=False):
        """Register the actual worker before scheduling it. Continuations retain the original queue."""
        async with self._chat_transaction(chat_id) as (db, chat):
            row = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            if (
                not chat
                or chat.user_id != actor_id
                or not row
                or row.chat_id != chat_id
                or row.role != 'assistant'
                or row.user_id != actor_id
            ):
                return False
            prior = (row.meta or {}).get('steering_run')
            if prior and prior['task'] == task_id:
                return True
            if prior and not continuing:
                if (row.meta or {}).get('steering_origin'):
                    raise HTTPException(409, 'This queued reply already has a worker.')
                return False
            if prior and (row.parent_id != prior.get('parent') or row.model_id != prior.get('model')):
                return False
            record = {
                **(prior or {}),
                'parent': row.parent_id,
                'model': row.model_id,
                'task': task_id,
                'tasks': [*(prior or {}).get('tasks', []), task_id],
                'published': False,
                'confirmed': False,
            }
            row.meta = {**(row.meta or {}), 'steering_run': record}
            return True

    async def publish_steering_output(self, chat_id, reply_id, task_id, output):
        """The worker just persisted this exact output. Pending cards or missing tool results hold the queue."""
        if not task_id or not isinstance(output, list):
            return False
        results = {
            item.get('call_id')
            for item in output
            if isinstance(item, dict)
            and item.get('type') == 'function_call_output'
            and item.get('status', 'completed') == 'completed'
        }
        if any(
            isinstance(item, dict)
            and (
                item.get('status') in {'pending', 'queued', 'requires_approval', 'in_progress'}
                or item.get('type') == 'function_call'
                and (item.get('call_id') or item.get('id')) not in results
            )
            for item in output
        ):
            return False
        async with self._chat_transaction(chat_id) as (db, chat):
            row = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            record = (row.meta or {}).get('steering_run') if row and row.chat_id == chat_id else None
            if (
                not record
                or not chat
                or chat.user_id != row.user_id
                or record['task'] != task_id
                or not row.done
                or str(row.model_id).startswith('agent:')
                or row.parent_id != record['parent']
                or row.model_id != record['model']
                or (row.output or []) != self._clean_null_bytes(output)
            ):
                return False
            row.meta = {
                **row.meta,
                'steering_run': {**record, 'published': self._steering_digest(row.content or '', row.output or [])},
            }
            return True

    async def confirm_steering_task(self, chat_id, reply_id, actor_id, task_id, *, run=None):
        """Only the exiting executor can acknowledge its task. Redis membership cannot release a queue."""
        async with self._chat_transaction(chat_id) as (db, chat):
            row = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            record = (row.meta or {}).get('steering_run') if row and row.chat_id == chat_id else None
            if not record or not chat or row.user_id != actor_id or chat.user_id != actor_id:
                return False
            if task_id not in record['tasks']:
                return False
            tasks = [key for key in record['tasks'] if key != task_id]
            confirmed = bool(
                not tasks
                and record['published'] == self._steering_digest(row.content or '', row.output or [])
                and row.done
                and row.parent_id == record['parent']
                and row.model_id == record['model']
            )
            record = {**record, 'tasks': tasks, 'confirmed': confirmed}
            if confirmed and record.get('entries'):
                record['retry_run'] = self._steering_retry_run(run or {})
            row.meta = {**row.meta, 'steering_run': record}
            return confirmed

    async def enqueue_steering(self, chat_id, reply_id, user, incoming):
        """Append an immutable queue identity and the pending user message in one transaction."""
        mid = incoming.get('id')
        if not isinstance(mid, str) or not mid:
            return False
        async with self._chat_transaction(chat_id) as (db, chat):
            row = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            record = (row.meta or {}).get('steering_run') if row and row.chat_id == chat_id else None
            if not chat or chat.user_id != user.id or not record or row.user_id != user.id or row.role != 'assistant':
                return False
            content, files = self._clean_null_bytes([incoming.get('content', ''), incoming.get('files') or []])
            fingerprint = self._steering_digest(content, files)
            entries = dict(record.get('entries') or {})
            known = entries.get(mid) or (record.get('consumed') or {}).get(mid)
            if known is not None:
                if known != fingerprint:
                    raise HTTPException(409, 'Queued message ID already belongs to a different request.')
                return 'retry' if record['confirmed'] else True
            if record['confirmed'] or row.done or row.parent_id != record['parent'] or row.model_id != record['model']:
                return False
            if await db.get(ChatMessage, f'{chat_id}-{mid}'):
                raise HTTPException(409, 'Message already exists or its parent has changed.')
            message = {
                'id': mid,
                'parentId': reply_id,
                'childrenIds': [],
                'role': 'user',
                'content': content,
                'model': record['model'],
                'user_id': user.id,
                'user': {'id': user.id, 'name': user.name},
                'timestamp': int(time.time()),
                'meta': {'status': 'pending'},
                **({'files': files} if files else {}),
            }
            row.data = {**(row.data or {}), 'childrenIds': [*((row.data or {}).get('childrenIds') or []), mid]}
            chat.updated_at = int(time.time())
            await ChatMessages.upsert_message(mid, chat_id, user.id, message, db=db)
            row.meta = {**row.meta, 'steering_run': {**record, 'entries': {**entries, mid: fingerprint}}}
            return True

    @staticmethod
    def _steering_digest(content, files):
        return hashlib.sha256(
            JSONCodec.dumps([content, files], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest()

    async def claim_agent_steering(self, chat_id, reply_id, user_id, task_id):
        """Commit a single in-flight delivery before the runner writes to the native session."""
        async with self._chat_transaction(chat_id) as (db, chat):
            reply = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            if not chat or chat.archived or chat.user_id != user_id or not reply or reply.chat_id != chat_id:
                return None
            run = (reply.meta or {}).get('steering_run') or {}
            execution = (reply.meta or {}).get('agent_execution') or {}
            entries = dict(run.get('entries') or {})
            if (
                not entries
                or not task_id
                or reply.user_id != user_id
                or reply.role != 'assistant'
                or reply.done is not False
                or run.get('confirmed')
                or run.get('published')
                or not str(reply.model_id).startswith('agent:')
                or reply.model_id != run.get('model')
                or reply.parent_id != run.get('parent')
                or run.get('task') != task_id
                or task_id not in run.get('tasks', [])
                or execution.get('state') != 'running'
                or execution.get('task_id') != task_id
                or execution.get('chat_id') != chat_id
                or execution.get('message_id') != reply_id
                or execution.get('user_id') != user_id
                or run.get('sending')
            ):
                return None
            mid = next(iter(entries))
            message = await db.get(ChatMessage, f'{chat_id}-{mid}', with_for_update=True)
            if (
                not message
                or message.chat_id != chat_id
                or message.user_id != user_id
                or message.parent_id != reply_id
                or message.role != 'user'
                or message.files
                or not isinstance(message.content, str)
                or not message.content.strip()
                or (message.meta or {}).get('status') != 'pending'
                or self._steering_digest(message.content, []) != entries[mid]
            ):
                return None
            # An ambiguous transport outcome is never eligible for a second dispatch.
            consumed = {**run.get('consumed', {}), mid: entries.pop(mid)}
            reply.meta = {
                **reply.meta,
                'steering_run': {**run, 'consumed': consumed, 'entries': entries, 'sending': mid},
            }
            message.meta = {**message.meta, 'status': 'sending'}
            return {'id': mid, 'content': message.content}

    async def settle_agent_steering(self, chat_id, reply_id, user_id, task_id, mid, status) -> bool:
        if status not in ('delivered', 'uncertain') or not mid:
            return False
        async with self._chat_transaction(chat_id) as (db, chat):
            reply = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
            run = (reply.meta or {}).get('steering_run') if reply and reply.chat_id == chat_id else None
            if (
                not run
                or not chat
                or chat.user_id != user_id
                or reply.user_id != user_id
                or run.get('sending') != mid
                or run.get('task') != task_id
            ):
                return False
            message = await db.get(ChatMessage, f'{chat_id}-{mid}', with_for_update=True)
            if (
                not message
                or message.chat_id != chat_id
                or message.user_id != user_id
                or message.parent_id != reply_id
                or message.role != 'user'
                or self._steering_digest(message.content, message.files or []) != run['consumed'][mid]
            ):
                return False
            message.meta = {**(message.meta or {}), 'status': status}
            reply.meta = {**reply.meta, 'steering_run': {**run, 'sending': None}}
            return True

    async def take_steering_messages(self, db, chat, reply_id, actor_id):
        """Claim one batch within the transaction that creates its successor reply."""
        row = await db.get(ChatMessage, f'{chat.id}-{reply_id}', with_for_update=True)
        record = (row.meta or {}).get('steering_run') if row and row.chat_id == chat.id else None
        if (
            not record
            or not record['confirmed']
            or record['tasks']
            or record['published'] != self._steering_digest(row.content or '', row.output or [])
            or not row.done
            or chat.user_id != actor_id
            or row.user_id != actor_id
            or row.parent_id != record['parent']
            or row.model_id != record['model']
        ):
            return []
        dispatch = record.get('dispatch')
        if dispatch:
            successor = await db.get(ChatMessage, f'{chat.id}-{dispatch["reply"]}', with_for_update=True)
            combined = await db.get(ChatMessage, f'{chat.id}-{dispatch["user"]}', with_for_update=True)
            if (
                not successor
                or not combined
                or successor.chat_id != chat.id
                or combined.chat_id != chat.id
                or (successor.meta or {}).get('steering_run')
                or successor.done
                or successor.output
                or successor.content
                or successor.parent_id != dispatch['user']
                or combined.parent_id != reply_id
                or self._steering_digest(combined.content, combined.files or []) != dispatch['digest']
            ):
                return []
            return [
                {
                    'id': dispatch['user'],
                    'parentId': reply_id,
                    'model': record['model'],
                    'role': 'user',
                    'content': combined.content,
                    'files': combined.files or [],
                    'meta': {'status': 'pending'},
                    '_prepared_reply': dispatch['reply'],
                    '_saved_run': dispatch['run'],
                }
            ]
        if not record.get('entries'):
            return []
        entries = record['entries']
        batch = []
        for mid, fingerprint in entries.items():
            queued = await db.get(ChatMessage, f'{chat.id}-{mid}', with_for_update=True)
            if (
                not queued
                or queued.chat_id != chat.id
                or queued.parent_id != reply_id
                or queued.user_id != actor_id
                or queued.role != 'user'
                or self._steering_digest(queued.content, queued.files or []) != fingerprint
            ):
                return []
            batch.append(
                {
                    'id': mid,
                    'parentId': reply_id,
                    'content': queued.content,
                    'files': queued.files or [],
                    'model': record['model'],
                    'role': 'user',
                    'meta': {'status': 'pending'},
                }
            )
        batch[0]['_saved_run'] = record.get('retry_run') or {}
        row.meta = {
            **row.meta,
            'steering_run': {**record, 'entries': {}, 'consumed': {**record.get('consumed', {}), **entries}},
        }
        # The dispatch rewrites the parent with populate_existing under the same
        # transaction. Flush first so sessions with autoflush disabled retain this claim.
        await db.flush()
        return batch

    @staticmethod
    def _steering_retry_run(run):
        # Retry from current live access; private prompts, variables, socket IDs and credentials
        # are never copied into the durable dispatch receipt.
        retry_run = {
            key: run[key]
            for key in ('model_id', 'tool_ids', 'skill_ids', 'filter_ids', 'machine_id', 'terminal_id', 'features')
            if key in run
        }
        params = (run.get('chat_context') or {}).get('params') or {}
        mode = params.get('tool_approval_mode')
        retry_run['chat_context'] = {'params': {'tool_approval_mode': mode} if mode in {'full', 'ask', 'auto'} else {}}
        return retry_run

    async def record_steering_dispatch(self, db, chat_id, source_id, user_message, reply_id, run):
        source = await db.get(ChatMessage, f'{chat_id}-{source_id}', with_for_update=True)
        successor = await db.get(ChatMessage, f'{chat_id}-{reply_id}', with_for_update=True)
        record = source.meta['steering_run']
        if record.get('dispatch'):
            return
        dispatch = {
            'user': user_message['id'],
            'reply': reply_id,
            'run': record.get('retry_run') or self._steering_retry_run(run),
            'digest': self._steering_digest(user_message['content'], user_message.get('files') or []),
        }
        source.meta = {**source.meta, 'steering_run': {**record, 'dispatch': dispatch}}
        successor.meta = {**(successor.meta or {}), 'steering_origin': source_id}

    async def claim_agent_execution(self, chat_id: str, message_id: str, execution: dict) -> bool:
        """Persist a single starting execution for this chat before remote effects."""
        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None or chat.archived or await ChatMessages.get_unconfirmed_agent_execution(chat_id, db=session):
                return False
            row = await session.get(ChatMessage, f'{chat_id}-{message_id}', with_for_update=True)
            if (
                row is None
                or row.chat_id != chat_id
                or row.role != 'assistant'
                or not execution.get('user_id')
                or row.user_id != execution.get('user_id')
                or (row.meta or {}).get('agent_execution')
                or not execution.get('task_id')
            ):
                return False
            row.meta = {
                **(row.meta or {}),
                'agent_execution': {
                    **execution,
                    'chat_id': chat_id,
                    'message_id': message_id,
                    'state': 'starting',
                    'output_published': False,
                    'remote_completed': False,
                    'output_journal_version': 1,
                    'output_journal': {'frames': [], 'bytes': 0},
                },
            }
            return True

    async def get_agent_approval_output(self, chat_id: str, message_id: str, task_id: str) -> list | None:
        # Approval polling needs only the owning reply's normalized output column.
        async with get_async_db_context() as session:
            record = ChatMessage.meta['agent_execution']
            result = await session.execute(
                select(ChatMessage.output).where(
                    ChatMessage.id == f'{chat_id}-{message_id}',
                    ChatMessage.chat_id == chat_id,
                    record['task_id'].as_string() == task_id,
                    record['stop_recovering'].as_boolean().is_not(True),
                )
            )
            row = result.one_or_none()
            return (row[0] or []) if row is not None else None

    async def get_agent_execution(self, chat_id: str, message_id: str) -> dict | None:
        # Read only normalized server-owned state, never the client-editable history.
        async with get_async_db_context() as session:
            execution = await session.scalar(
                select(ChatMessage.meta['agent_execution']).where(
                    ChatMessage.chat_id == chat_id, ChatMessage.id == f'{chat_id}-{message_id}'
                )
            )
        return self._agent_execution_state(execution)

    @staticmethod
    def _agent_execution_state(record: dict | None) -> dict | None:
        if record is None:
            return None
        state = strip_agent_output_journal({'agent_execution': record}, keep_retention_state=True)['agent_execution']
        if record.get('output_journal_version') == 1:
            state = {**state, 'output_cursor': len(record['output_journal']['frames'])}
        return state

    async def acquire_agent_stop(
        self, chat_id: str, message_id: str, task_id: str, attempt_id: str, *, recover_unpublished: bool = False
    ) -> dict | None:
        # Live cleanup and recovery share one DELETE attempt. Expiry permits
        # another attempt, while completion still requires executor proof.
        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None:
                return None
            row = await session.get(ChatMessage, f'{chat_id}-{message_id}', with_for_update=True)
            record = (row.meta or {}).get('agent_execution') if row and row.chat_id == chat_id else None
            if not record or record.get('task_id') != task_id or record['state'] == 'completed':
                return None
            attempt = record.get('stop_attempt') or {}
            now = time.time()
            if attempt.get('id') != attempt_id and attempt.get('expires_at', 0) > now:
                return None
            recovering = record.get('stop_recovering') is True
            if record.get('output_journal_version') == 1 and record.get('output_published') is not True:
                if not recover_unpublished or not record.get('session_id'):
                    return None
                recovering = True
            updated = {
                **record,
                'state': 'stopping',
                'stop_attempt': {'id': attempt_id, 'expires_at': now + AGENT_STOP_ATTEMPT_TTL_SECONDS},
            }
            if recovering:
                updated['stop_recovering'] = True
            row.meta = {**row.meta, 'agent_execution': updated}
            return self._agent_execution_state(updated)

    async def append_agent_output_frame(
        self,
        chat_id: str,
        message_id: str,
        task_id: str,
        session_id: str,
        sequence: int,
        data: str,
        *,
        stop_attempt_id: str | None = None,
    ) -> Literal['stored', 'capacity'] | None:
        # Retain the exact received frame before acknowledging it to the terminal.
        if not session_id or type(sequence) is not int or sequence < 1 or not isinstance(data, str):
            return None
        frame = {'sequence': sequence, 'data': data}
        frame_size = len(data.encode('utf-8'))
        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None:
                return None
            row = await session.get(ChatMessage, f'{chat_id}-{message_id}', with_for_update=True)
            record = (row.meta or {}).get('agent_execution') if row and row.chat_id == chat_id else None
            if (
                not record
                or record.get('task_id') != task_id
                or record.get('session_id') != session_id
                or record['state'] not in UNCONFIRMED_AGENT_STATES
                or record.get('output_published') is True
                or record.get('output_journal_version') != 1
            ):
                return None
            journal = record['output_journal']
            frames = journal['frames']
            if record.get('stop_recovering') and (
                not stop_attempt_id or (record.get('stop_attempt') or {}).get('id') != stop_attempt_id
            ):
                return None
            if sequence <= len(frames):
                if frames[sequence - 1] != frame:
                    return None
                return 'capacity' if record.get('output_capacity_reached') and sequence == len(frames) else 'stored'
            if sequence != len(frames) + 1:
                return None

            size = journal['bytes'] + frame_size
            if record.get('output_capacity_reached') or frame_size > AGENT_NATIVE_OUTPUT_RESERVE_BYTES:
                if record.get('output_retention_blocked') is not True:
                    row.meta = {**row.meta, 'agent_execution': {**record, 'output_retention_blocked': True}}
                return None

            updated = dict(record)
            updated.pop('output_retention_blocked', None)
            at_capacity = sequence > AGENT_NATIVE_OUTPUT_MAX_EVENTS or size > AGENT_NATIVE_OUTPUT_MAX_BYTES
            if at_capacity:
                updated['output_capacity_reached'] = True
            updated['output_journal'] = {'frames': [*frames, frame], 'bytes': size}
            row.meta = {**row.meta, 'agent_execution': updated}
            return 'capacity' if at_capacity else 'stored'

    async def update_agent_execution(
        self,
        chat_id: str,
        message_id: str,
        task_id: str,
        *,
        complete_reply: bool = False,
        output_cursor: int | None = None,
        stop_attempt_id: str | None = None,
        release_stop_attempt: bool = False,
        **updates,
    ) -> bool:
        """Advance only the execution that owns the reply."""
        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None:
                return False
            row = await session.get(ChatMessage, f'{chat_id}-{message_id}', with_for_update=True)
            record = (row.meta or {}).get('agent_execution') if row and row.chat_id == chat_id else None
            if not record or record['task_id'] != task_id:
                return False
            attempt = record.get('stop_attempt') or {}
            if release_stop_attempt:
                if not stop_attempt_id or attempt.get('id') != stop_attempt_id:
                    return False
                updated_record = {key: value for key, value in record.items() if key != 'stop_attempt'}
                row.meta = {**row.meta, 'agent_execution': updated_record}
                return True
            if stop_attempt_id is not None and attempt.get('id') != stop_attempt_id:
                return False
            if (complete_reply or updates.get('remote_completed') is True) and attempt and not stop_attempt_id:
                return False
            if record.get('stop_recovering') and updates.get('output_published') is True and not stop_attempt_id:
                return False
            state = updates.get('state', record['state'])
            if state not in (*UNCONFIRMED_AGENT_STATES, 'completed'):
                return False
            if (record['state'] == 'completed' or complete_reply) and state != 'completed':
                return False
            if record['state'] in ('stopping', 'unconfirmed') and state in ('starting', 'running'):
                # A late start response can identify the session without clearing a stop.
                updates['state'] = record['state']
            for key in (
                'user_id',
                'chat_id',
                'message_id',
                'model',
                'model_id',
                'provider',
                'machine_identity',
                'terminal_identity',
                'task_id',
                'automation_id',
                'output_journal',
                'output_journal_version',
                'output_retention_blocked',
                'output_capacity_reached',
                'stop_attempt',
                'stop_recovering',
            ):
                updates.pop(key, None)
            for key in ('machine_id', 'terminal_id', 'cwd', 'session_id'):
                if record.get(key) is not None:
                    updates.pop(key, None)
            proof_fields = ('output_published', 'remote_completed')
            for key in proof_fields:
                if updates.get(key) is not True:
                    updates.pop(key, None)
            if updates.get('output_incomplete') is not True:
                updates.pop('output_incomplete', None)
            if updates.get('output_published') is True and record.get('output_journal_version') == 1:
                if (
                    type(output_cursor) is not int
                    or output_cursor != len(record['output_journal']['frames'])
                    or record.get('output_retention_blocked') is True
                ):
                    return False
            updated_record = {**record, **updates}
            if (
                updated_record.get('output_journal_version') == 1
                and updated_record.get('remote_completed') is True
                and updated_record.get('output_published') is not True
            ):
                return False
            if state == 'completed' and (
                not complete_reply or any(updated_record.get(key) is not True for key in proof_fields)
            ):
                return False
            if record['state'] != 'completed':
                row.meta = {**row.meta, 'agent_execution': updated_record}
            if complete_reply:
                # Release the execution fence together with the final reply.
                ended_at = row.meta.get('response_ended_at') or time.time()
                row.meta = {**row.meta, 'response_ended_at': ended_at}
                row.done = True
                if updated_record.get('output_incomplete') is True:
                    row.error = AGENT_OUTPUT_INCOMPLETE_ERROR
                row.updated_at = int(ended_at)
                if isinstance(row.output, list):
                    row.output = [
                        {**item, 'status': 'incomplete'}
                        if isinstance(item, dict)
                        and item.get('status') in {'pending', 'queued', 'in_progress', 'requires_approval'}
                        else item
                        for item in row.output
                    ]
                run = row.meta.get('steering_run')
                if (
                    run
                    and run.get('task') == task_id
                    and updated_record.get('state') == 'completed'
                    and not updated_record.get('output_incomplete')
                    and all(updated_record.get(key) is True for key in proof_fields)
                ):
                    row.meta = {
                        **row.meta,
                        'steering_run': {
                            **run,
                            'published': self._steering_digest(row.content or '', row.output or []),
                        },
                    }
            return True

    async def _with_history(self, chat: Chat, db: AsyncSession) -> ChatModel:
        """The chat model with chat.history built from its message rows."""
        return (await self._with_histories([chat], db=db))[0]

    async def _with_histories(self, chats: list[Chat], db: AsyncSession) -> list[ChatModel]:
        """The chat models with chat.history built from their message rows, in one query."""
        messages = await ChatMessages.get_messages_maps_by_chat_ids([chat.id for chat in chats], db=db)
        return [
            ChatModel.model_validate(chat).model_copy(
                update={
                    'chat': {
                        **(chat.chat or {}),
                        'history': {'messages': messages.get(chat.id, {}), 'currentId': chat.current_message_id},
                    }
                }
            )
            for chat in chats
        ]

    @staticmethod
    def _without_history(chat: dict) -> dict:
        """The chat blob as stored: its messages live in chat_message rows."""
        return {key: value for key, value in chat.items() if key not in ('history', 'messages')}

    @staticmethod
    def _history_messages(chat: dict, user_id: str) -> dict:
        """The messages a client sent with a chat, each with its author; a legacy list becomes a chain."""
        history = chat.get('history') if isinstance(chat.get('history'), dict) else {}
        messages = history.get('messages') if isinstance(history.get('messages'), dict) else None
        if messages is None and isinstance(chat.get('messages'), list):
            messages = {}
            parent_id = None
            for index, message in enumerate(chat['messages']):
                if isinstance(message, dict):
                    # Ids by position, so saving the same list again updates these messages.
                    message_id = str(message.get('id') or index)
                    messages[message_id] = {
                        **message,
                        'id': message_id,
                        'parentId': message.get('parentId') or parent_id,
                    }
                    parent_id = message_id
        authored = {}
        for message_id, message in (messages or {}).items():
            if isinstance(message, dict):
                author_id = message.get('user_id') or (
                    message['user'].get('id') if isinstance(message.get('user'), dict) else None
                )
                authored[message_id] = {**message, 'user_id': author_id if isinstance(author_id, str) else user_id}
        return authored

    def get_current_message_id(self, chat: dict | None) -> str | None:
        chat = chat or {}
        history = chat.get('history') if isinstance(chat.get('history'), dict) else {}
        current_id = history.get('currentId') or chat.get('currentId') or chat.get('branchPointMessageId')
        if current_id:
            return current_id

        messages = chat.get('messages')
        if isinstance(messages, list):
            for message in reversed(messages):
                if isinstance(message, dict) and message.get('id'):
                    return message['id']

        return None

    def _sanitize_chat_row(self, chat_item):
        """
        Clean a Chat SQLAlchemy model's title + chat JSON,
        and return True if anything changed.
        """
        changed = False

        # Clean title
        if chat_item.title:
            cleaned = self._clean_null_bytes(chat_item.title)
            if cleaned != chat_item.title:
                chat_item.title = cleaned
                changed = True

        # Clean JSON
        if chat_item.chat:
            cleaned = self._clean_null_bytes(chat_item.chat)
            if cleaned != chat_item.chat:
                chat_item.chat = cleaned
                changed = True

        return changed

    @staticmethod
    def _last_descendant_id(messages: dict, message_id: str) -> str:
        seen_ids = set()
        while message_id in messages and message_id not in seen_ids:
            seen_ids.add(message_id)
            message = messages[message_id]
            child_ids = message.get('childrenIds') if isinstance(message, dict) else []
            child_ids = child_ids if isinstance(child_ids, list) else []
            # Skip malformed messages and stale links when recovering the branch.
            next_id = next(
                (
                    child_id
                    for child_id in reversed(child_ids)
                    if isinstance(child_id, str)
                    and child_id not in seen_ids
                    and isinstance(child := messages.get(child_id), dict)
                    and child.get('id') == child_id
                    and child.get('role')
                    and child.get('parentId') == message_id
                    # A queued message waits in the queue, not on the branch shown.
                    and not (
                        (child.get('meta') or {}).get('status') == 'pending'
                        and (child.get('meta') or {}).get('internal') is not True
                    )
                ),
                None,
            )
            if not next_id:
                break
            message_id = next_id
        return message_id

    @staticmethod
    def _add_child_id_to_parent(messages: dict, parent_id: str | None, child_id: str) -> bool:
        parent = messages.get(parent_id) if parent_id else None
        if not isinstance(parent, dict):
            return False

        child_ids = parent.get('childrenIds')
        if not isinstance(child_ids, list):
            child_ids = []
            parent['childrenIds'] = child_ids

        if child_id in child_ids:
            return False

        child_ids.append(child_id)
        return True

    def _repair_chat_current_id(self, chat: dict) -> bool:
        history = chat.get('history')
        if not isinstance(history, dict):
            return False

        messages = history.get('messages')
        if not isinstance(messages, dict):
            return False

        changed = False
        for message_id, message in messages.items():
            if not isinstance(message, dict):
                continue
            changed = self._add_child_id_to_parent(messages, message.get('parentId'), message_id) or changed

        current_id = history.get('currentId')
        current_message = messages.get(current_id)
        output = []
        if isinstance(current_message, dict):
            output = current_message.get('output') or []

        output_role = next(
            (item.get('role') for item in output if isinstance(item, dict) and item.get('role')),
            None,
        )
        current_is_bad_leaf = (
            isinstance(current_message, dict)
            and output_role == 'assistant'
            and current_message.get('parentId') is None
            and not current_message.get('timestamp')
            and len(messages) > 1
        )
        if (
            isinstance(current_message, dict)
            and current_message.get('id')
            and current_message.get('role')
            and not current_is_bad_leaf
        ):
            last_descendant_id = self._last_descendant_id(messages, current_id)
            if last_descendant_id != current_id:
                history['currentId'] = last_descendant_id
                return True

            return changed

        latest_leaf_id = None
        latest_timestamp = -1
        for message_id, message in messages.items():
            if not isinstance(message, dict) or not message.get('role'):
                continue

            children_ids = message.get('childrenIds') if isinstance(message.get('childrenIds'), list) else []
            timestamp = message.get('timestamp') or 0
            if len(children_ids) == 0 and timestamp > latest_timestamp:
                latest_leaf_id = message_id
                latest_timestamp = timestamp

        if not latest_leaf_id or latest_leaf_id == current_id:
            return changed

        history['currentId'] = latest_leaf_id
        return True

    async def require_chat_creation_permission(self, user_id: str, db: AsyncSession | None = None) -> None:
        from fastapi import HTTPException
        from open_webui.constants import ERROR_MESSAGES
        from open_webui.models.config import Config
        from open_webui.models.users import Users
        from open_webui.utils.access_control import get_permissions

        user = await Users.get_user_by_id(user_id, db=db)
        if user and user.role == 'admin':
            return
        if not user:
            raise HTTPException(status_code=403, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

        permissions = await get_permissions(user_id, await Config.get('user.permissions'), db=db)
        chat_permissions = permissions.get('chat', {})
        if chat_permissions.get('temporary') and chat_permissions.get('temporary_enforced'):
            raise HTTPException(status_code=403, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

    async def insert_new_chat(
        self,
        id: str,
        user_id: str,
        form_data: ChatForm,
        db: AsyncSession | None = None,
        *,
        internal_meta: dict | None = None,
        automation_id: str | None = None,
        timer_at: int | None = None,
        branch_citations: bool = True,
    ) -> ChatModel | None:
        await self.require_chat_creation_permission(user_id, db=db)
        async with get_async_db_context(db) as session:
            meta = {k: v for k, v in (internal_meta or {}).items() if k not in AUTOMATION_LINK_FIELDS}
            # Only the runner supplies this argument. Its run row is written after the reply.
            if automation_id:
                meta.update(automation_id=automation_id, automation_chat_id=id)
            chat = ChatModel(
                **{
                    'id': id,
                    'user_id': user_id,
                    'title': self._clean_null_bytes(
                        form_data.chat['title'] if 'title' in form_data.chat else 'New Chat'
                    ),
                    'chat': self._clean_null_bytes(_with_automation_link(form_data.chat, automation_id)),
                    'folder_id': form_data.folder_id,
                    'task_id': form_data.task_id,
                    'meta': {**meta, **({'citation_scope': 'branch'} if branch_citations else {})},
                    'timer_at': timer_at,
                    'variables': form_data.variables or {},
                    'current_message_id': self.get_current_message_id(form_data.chat),
                    'created_at': int(time.time()),
                    'updated_at': int(time.time()),
                    'last_read_at': int(time.time()),
                }
            )

            chat_item = Chat(**{**chat.model_dump(), 'chat': self._without_history(chat.chat)})
            session.add(chat_item)
            await session.flush()
            ChatMessages.insert_messages(id, self._history_messages(chat.chat, user_id), db=session)
            await session.commit()
            return chat

    async def get_internal_chat_ids_by_parent_id(self, parent_chat_id: str, user_id: str) -> list[str]:
        async with get_async_db_context() as session:
            result = await session.execute(
                select(Chat.id).where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['parent_chat_id'].as_string() == parent_chat_id,
                )
            )
            return list(result.scalars().all())

    async def get_chat_ids_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> list[str]:
        async with get_async_db_context(db) as session:
            result = await session.execute(select(Chat.id).filter_by(user_id=user_id))
            return list(result.scalars().all())

    async def get_chat_ids_by_user_id_and_folder_id(
        self, user_id: str, folder_id: str, db: AsyncSession | None = None
    ) -> list[str]:
        async with get_async_db_context(db) as session:
            result = await session.execute(select(Chat.id).filter_by(user_id=user_id, folder_id=folder_id))
            return list(result.scalars().all())

    async def get_children_by_parent_id(self, parent_chat_id: str, user_id: str) -> list:
        async with get_async_db_context() as session:
            result = await session.execute(
                select(Chat.id, Chat.title, Chat.meta, Chat.timer_at, Chat.created_at)
                .where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['parent_chat_id'].as_string() == parent_chat_id,
                )
                .order_by(Chat.created_at.desc())
            )
            return list(result.all())

    async def get_internal_chat_by_note_id(
        self, note_id: str, user_id: str, db: AsyncSession | None = None
    ) -> ChatModel | None:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['type'].as_string() == 'note',
                    Chat.meta['note_id'].as_string() == note_id,
                )
                .order_by(Chat.updated_at.desc(), Chat.created_at.desc())
            )
            chat = result.scalars().first()
            return ChatModel.model_validate(chat) if chat else None

    async def get_internal_chats_by_note_id(
        self, note_id: str, user_id: str, db: AsyncSession | None = None
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['type'].as_string() == 'note',
                    Chat.meta['note_id'].as_string() == note_id,
                )
                .order_by(Chat.updated_at.desc(), Chat.created_at.desc())
            )
            return [ChatModel.model_validate(chat) for chat in result.scalars().all()]

    async def get_internal_chat_ids_by_note_id(self, note_id: str, db: AsyncSession | None = None) -> list[str]:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.id).where(
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['type'].as_string() == 'note',
                    Chat.meta['note_id'].as_string() == note_id,
                )
            )
            return list(result.scalars().all())

    def _chat_import_form_to_chat_model(self, user_id: str, form_data: ChatImportForm) -> ChatModel:
        form_data.chat = _with_automation_link(copy_chat_without_context_state(form_data.chat))
        id = str(uuid.uuid4())
        chat = ChatModel(
            **{
                'id': id,
                'user_id': user_id,
                'title': self._clean_null_bytes(form_data.chat['title'] if 'title' in form_data.chat else 'New Chat'),
                'chat': self._clean_null_bytes(form_data.chat),
                'meta': {
                    key: value
                    for key, value in (form_data.meta or {}).items()
                    if key not in ('agent', 'agent_execution', 'tags', 'creation_fingerprint', 'run', 'timer_claim_id')
                    and key not in AUTOMATION_LINK_FIELDS
                },
                'variables': form_data.variables or {},
                'pinned': form_data.pinned,
                'archived': form_data.archived,
                'folder_id': form_data.folder_id,
                'current_message_id': form_data.current_message_id or self.get_current_message_id(form_data.chat),
                'created_at': (form_data.created_at if form_data.created_at else int(time.time())),
                'updated_at': (form_data.updated_at if form_data.updated_at else int(time.time())),
                'last_read_at': int(time.time()),
            }
        )
        messages = list((chat.chat.get('history', {}).get('messages') or {}).values())
        messages.extend(chat.chat.get('messages') or [])
        for message in messages:
            message['user_id'] = (
                message.get('user_id')
                or (message['user'].get('id') if isinstance(message.get('user'), dict) else None)
                or user_id
            )
        return chat

    async def import_chats(
        self,
        user_id: str,
        chat_import_forms: list[ChatImportForm],
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        await self.require_chat_creation_permission(user_id, db=db)
        async with get_async_db_context(db) as session:
            from open_webui.utils.access_control.folders import has_folder_write_access

            # Validate folder_id references — clear any that don't exist
            folder_ids = {f.folder_id for f in chat_import_forms if f.folder_id}
            existing = set()
            for fid in folder_ids:
                if await has_folder_write_access(user_id, fid, db=session):
                    existing.add(fid)

            cleared = 0
            for form in chat_import_forms:
                if form.folder_id and form.folder_id not in existing:
                    form.folder_id = None
                    cleared += 1
            if cleared:
                log.info('Import: cleared %d dangling folder_id(s) for user %s', cleared, user_id)

            chats = [self._chat_import_form_to_chat_model(user_id, form_data) for form_data in chat_import_forms]
            session.add_all(Chat(**{**chat.model_dump(), 'chat': self._without_history(chat.chat)}) for chat in chats)
            await session.flush()
            for chat in chats:
                ChatMessages.insert_messages(chat.id, self._history_messages(chat.chat, user_id), db=session)
            await session.commit()

            tags = {}
            for form_data, imported_chat in zip(chat_import_forms, chats):
                names = (form_data.meta or {}).get('tags')
                if isinstance(names, list):
                    tags[imported_chat.id] = [get_tag_id(name) for name in names if isinstance(name, str)]
            await Tags.add_tags_to_resources('chat', tags, user_id)

            return chats

    async def update_chat_by_id(
        self,
        id: str,
        chat: dict,
        db: AsyncSession | None = None,
        *,
        touch: bool = True,
    ) -> ChatModel | None:
        """Patch top-level chat keys; history is merged so stale writers don't drop messages."""
        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                if 'history' not in chat and isinstance(chat.get('messages'), list):
                    listed = self._history_messages(chat, chat_item.user_id)
                    stored_ids = set(
                        (await session.execute(select(ChatMessage.id).where(ChatMessage.chat_id == id))).scalars()
                    )
                    # Only a chat kept by its list takes it; a chat kept by its history ignores the copy.
                    if not stored_ids or any(f'{id}-{message_id}' in stored_ids for message_id in listed):
                        chat = {**chat, 'history': {'messages': listed}}

                stored = self._without_history(chat_item.chat or {})
                automation_id = (chat_item.meta or {}).get('automation_id')
                updated = _with_automation_link({**stored, **chat}, automation_id)
                if 'machine_id' in chat:
                    updated.pop('terminal_id', None)  # former name; would otherwise linger in the merge
                if 'history' in chat:
                    stored = {
                        **stored,
                        'history': {
                            'messages': await ChatMessages.get_messages_map_by_chat_id(id, db=session) or {},
                            'currentId': chat_item.current_message_id,
                        },
                    }
                    # The caller built its history from an earlier read; merge so messages saved since then survive.
                    existing_history = stored['history']
                    updated['history'] = self.merge_history(existing_history, chat['history'])
                    for mid, message in (stored.get('history', {}).get('messages') or {}).items():
                        if (message.get('user_id') or chat_item.user_id) != chat_item.user_id or (
                            message.get('role') == 'assistant'
                            and (
                                message.get('done') is False or updated['history']['messages'][mid].get('done') is False
                            )
                        ):
                            updated['history']['messages'][mid] = message
                    updated['history'] = self.merge_history(updated['history'], {})
                    self._repair_chat_current_id(updated)

                updated = self._clean_null_bytes(updated)
                chat_item.chat = self._without_history(updated)
                chat_item.title = updated.get('title', 'New Chat')
                if 'history' in chat:
                    chat_item.current_message_id = self.get_current_message_id(updated)

                if touch:
                    chat_item.updated_at = int(time.time())

                for mid in chat.get('history', {}).get('messages') or {}:
                    message = updated['history']['messages'].get(mid)
                    if message and message != (stored.get('history', {}).get('messages') or {}).get(mid):
                        await ChatMessages.upsert_message(
                            mid, id, message.get('user_id') or chat_item.user_id, message, db=session
                        )
                return ChatModel.model_validate(chat_item).model_copy(update={'chat': updated})
        except Exception:
            return

    async def update_chat_params_by_id(self, id: str, params: dict) -> ChatModel | None:
        async with self._chat_transaction(id) as (_, chat):
            if chat is None:
                return None

            stored = chat.chat or {}
            chat.chat = {
                **stored,
                'params': self._clean_null_bytes({**(stored.get('params') or {}), **params}),
            }
            return ChatModel.model_validate(chat)

    async def update_chat_variables_by_id(
        self,
        id: str,
        variables: dict | None,
        db: AsyncSession | None = None,
        *,
        touch: bool = True,
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat_item = await session.get(Chat, id)
                if chat_item is None:
                    return None

                chat_item.variables = variables if isinstance(variables, dict) else {}
                if touch:
                    chat_item.updated_at = int(time.time())

                await session.commit()
                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def update_chat_last_read_at_by_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> tuple[int, bool] | None:
        try:
            async with get_async_db_context(db) as session:
                row = (
                    await session.execute(select(Chat.updated_at, Chat.last_read_at).filter_by(id=id, user_id=user_id))
                ).one_or_none()
                if row is None:
                    return None

                last_read_at = int(time.time())
                was_unread = row.last_read_at is None or row.updated_at > row.last_read_at
                await session.execute(update(Chat).filter_by(id=id).values(last_read_at=last_read_at))
                await session.commit()
                return last_read_at, was_unread
        except Exception:
            return None

    async def mark_chat_unread_by_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> ChatTitleIdResponse | None:
        try:
            async with get_async_db_context(db) as session:
                row = (
                    await session.execute(
                        select(Chat.title, Chat.updated_at, Chat.created_at).filter_by(id=id, user_id=user_id)
                    )
                ).one_or_none()
                if row is None:
                    return None

                await session.execute(update(Chat).filter_by(id=id).values(last_read_at=0))
                await session.commit()
                return ChatTitleIdResponse(
                    id=id,
                    title=row.title,
                    updated_at=row.updated_at,
                    created_at=row.created_at,
                    last_read_at=0,
                )
        except Exception:
            return None

    async def mark_chats_read_by_folder_ids(
        self, user_id: str, folder_ids: list[str], db: AsyncSession | None = None
    ) -> int:
        if not folder_ids:
            return 0

        async with get_async_db_context(db) as session:
            result = await session.execute(
                update(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    Chat.meta['internal'].as_boolean().is_not(True),
                )
                .values(last_read_at=Chat.updated_at)
            )
            await session.commit()
            return result.rowcount or 0

    async def mark_chats_read_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> int:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                update(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.archived == False,
                    Chat.meta['internal'].as_boolean().is_not(True),
                )
                .values(last_read_at=Chat.updated_at)
            )
            await session.commit()
            return result.rowcount or 0

    async def update_chat_title_by_id(
        self, id: str, title: str, *, expected_title: str | None = None
    ) -> ChatModel | None:
        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None
                if expected_title is not None and chat_item.title != expected_title:
                    return None
                clean_title = self._clean_null_bytes(title)
                chat_item.title = clean_title
                chat_item.chat = {**(chat_item.chat or {}), 'title': clean_title}

                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def update_chat_tags_by_id(self, id: str, tags: list[str]) -> None:
        """Replace a chat's tags. Runs after every completion with tag generation enabled."""
        async with get_async_db_context() as session:
            owner_id = (await session.execute(select(Chat.user_id).filter_by(id=id))).scalar_one_or_none()
        if owner_id is not None:
            await Tags.set_resource_tags('chat', id, tags, owner_id)

    async def get_chat_title_by_id(self, id: str) -> str | None:
        async with get_async_db_context() as session:
            result = await session.execute(select(Chat.title).filter_by(id=id))
            row = result.first()
            if row is None:
                return None
            return row[0] or 'New Chat'

    @staticmethod
    def merge_history(existing_history: dict | None, incoming_history: dict | None) -> dict:
        existing = (existing_history or {}).get('messages') or {}
        incoming = (incoming_history or {}).get('messages') or {}
        merged = {
            message_id: {**message, 'childrenIds': []}
            for message_id, message in {**existing, **incoming}.items()
            if isinstance(message, dict)
        }

        for message_id, message in merged.items():
            previous = strip_agent_output_journal((existing.get(message_id) or {}).get('meta')) or {}
            meta = message.get('meta')
            protected_fields = (
                'tool_budget_accounting',
                'agent',
                'agent_execution',
                'program_calls',
                'steering_run',
                'steering_origin',
                'task_id',
                'run_id',
                'status',
                'internal',
                'request_context',
                'voice',
                'voice_provenance',
            )
            if isinstance(meta, dict) or any(key in previous for key in protected_fields):
                meta = dict(meta or {})
                for key in protected_fields:
                    if key in previous:
                        meta[key] = copy.deepcopy(previous[key])
                    else:
                        meta.pop(key, None)
                message['meta'] = meta
            parent_id = message.get('parentId')
            if parent_id in merged:
                merged[parent_id]['childrenIds'].append(message_id)

        current_id = (incoming_history or {}).get('currentId')
        if current_id not in merged:
            current_id = (existing_history or {}).get('currentId')
            if current_id not in merged:
                current_id = None

        return {**(existing_history or {}), **(incoming_history or {}), 'messages': merged, 'currentId': current_id}

    @staticmethod
    def delete_message_from_history(history: dict, message_id: str) -> set[str]:
        messages = history.get('messages') or {}
        message = messages.get(message_id)
        if not isinstance(message, dict):
            return set()

        parent_id = message.get('parentId')
        child_ids = [child_id for child_id in (message.get('childrenIds') or []) if child_id in messages]
        grandchild_ids = [
            grandchild_id
            for child_id in child_ids
            for grandchild_id in (messages.get(child_id, {}).get('childrenIds') or [])
            if grandchild_id in messages
        ]

        if parent_id in messages:
            messages[parent_id]['childrenIds'] = [
                child_id for child_id in (messages[parent_id].get('childrenIds') or []) if child_id != message_id
            ] + grandchild_ids

        for grandchild_id in grandchild_ids:
            messages[grandchild_id]['parentId'] = parent_id

        deleted_ids = {message_id, *child_ids}
        for deleted_id in deleted_ids:
            messages.pop(deleted_id, None)

        current_id = parent_id
        child_ids = (
            [child_id for child_id, child in messages.items() if child.get('parentId') is None]
            if current_id is None
            else messages.get(current_id, {}).get('childrenIds', [])
        )
        visited_ids = set()
        while child_ids and child_ids[-1] not in visited_ids:
            current_id = child_ids[-1]
            visited_ids.add(current_id)
            child_ids = messages.get(current_id, {}).get('childrenIds', [])
        history['currentId'] = current_id if current_id in messages else None
        return deleted_ids

    @staticmethod
    def upsert_message_to_history(history: dict, message_id: str, message: dict) -> dict:
        from open_webui.utils.chat_voice import public_voice_provenance

        messages = history.setdefault('messages', {})

        if message_id in messages:
            # Voice updates must not replace approval-resume metadata, and approval
            # pauses must retain speech and response timing already attached to this turn.
            existing_meta = messages[message_id].get('meta')
            existing_meta = existing_meta if isinstance(existing_meta, dict) else {}
            incoming_meta = message.get('meta')
            if isinstance(incoming_meta, dict):
                if set(incoming_meta) <= {'voice', 'task_id', 'run_id', 'response_started_at', 'response_ended_at'}:
                    message = {**message, 'meta': {**existing_meta, **incoming_meta}}
                else:
                    message = {
                        **message,
                        'meta': {
                            **{
                                key: existing_meta[key]
                                for key in ('voice', 'task_id', 'run_id', 'response_started_at', 'response_ended_at')
                                if key in existing_meta
                            },
                            **incoming_meta,
                        },
                    }
            provenance = public_voice_provenance(messages[message_id], messages[message_id].get('user_id'))
            if provenance and 'meta' in message:
                message = {**message, 'meta': {**(message.get('meta') or {}), 'voice_provenance': provenance}}
            accounting = (messages[message_id].get('meta') or {}).get('tool_budget_accounting')
            if accounting and 'meta' in message:
                # Server accounting must survive subsequent tool/assistant meta
                # updates and cannot be replaced by a stale browser message.
                message = {
                    **message,
                    'meta': {
                        **(messages[message_id].get('meta') or {}),
                        **(message.get('meta') or {}),
                        'tool_budget_accounting': accounting,
                    },
                }
            messages[message_id] = {
                **messages[message_id],
                **message,
            }
        else:
            message_parent_id = message.get('parentId')
            parent_id = message_parent_id
            if parent_id is None:
                for existing_id, existing_message in messages.items():
                    if message_id in existing_message.get('childrenIds', []):
                        parent_id = existing_id
                        break

            parent = messages.get(parent_id) if parent_id else None
            output = message.get('output') or []
            output_role = next(
                (item.get('role') for item in output if isinstance(item, dict) and item.get('role')),
                None,
            )
            role = message.get('role') or output_role
            if not role:
                parent_role = parent.get('role') if parent else None
                if parent_role == 'user':
                    role = 'assistant'
                elif parent_role == 'assistant':
                    role = 'user'
                else:
                    role = 'assistant'

            messages[message_id] = {
                **message,
                'id': message.get('id') or message_id,
                'parentId': message_parent_id if message_parent_id is not None else parent_id,
                'childrenIds': (message.get('childrenIds') if isinstance(message.get('childrenIds'), list) else []),
                'role': role,
                'timestamp': message.get('timestamp') or int(time.time()),
            }
            history['currentId'] = message_id

        saved_message = messages[message_id]
        if 'meta' in saved_message:
            saved_message['meta'] = strip_agent_output_journal(saved_message['meta'])
        ChatTable._add_child_id_to_parent(messages, saved_message.get('parentId'), message_id)
        return saved_message

    async def get_messages_map_by_chat_id(self, id: str) -> dict | None:
        """Message map for walking history (see ``get_message_list``)."""
        return await ChatMessages.get_messages_map_by_chat_id(id)

    async def get_message_by_id_and_message_id(self, id: str, message_id: str) -> dict | None:
        messages_map = await ChatMessages.get_messages_map_by_message_ids(id, [message_id])
        return messages_map.get(message_id)

    async def get_message_metadata(
        self,
        chat_id: str,
        message_id: str,
        metadata_key: Literal['files', 'sources', 'embeds'],
    ) -> Any | None:
        """Read one message metadata field without rebuilding the whole history."""
        async with get_async_db_context() as db:
            # Read the column directly; some stored rows cannot be validated as full ChatMessageModel objects.
            result = await db.execute(
                select(getattr(ChatMessage, metadata_key)).where(
                    ChatMessage.chat_id == chat_id, ChatMessage.id == f'{chat_id}-{message_id}'
                )
            )
            metadata_row = result.first()

        if metadata_row is not None:
            return metadata_row[0]

        return None

    async def insert_chat_turn(self, chat_id, user, user_message, message_ids, *, agent_turn: bool = False):
        from fastapi import HTTPException

        if not await self.has_chat_access(chat_id, user, permission='write'):
            raise HTTPException(403, 'Chat continuation is not allowed.')
        async with self._chat_transaction(chat_id) as (db, chat):
            if not chat:
                raise HTTPException(404, 'Chat not found.')
            user_message_id = (user_message or {}).get('id')
            assistant_ids = [assistant_message.get('message_id') for assistant_message in message_ids]
            ids = [user_message_id, *assistant_ids] if user_message else assistant_ids
            if not all(isinstance(mid, str) and mid for mid in ids) or len(set(ids)) != len(ids):
                raise HTTPException(409, 'Message already exists or has an invalid ID.')
            messages = await ChatMessages.get_messages_map_by_message_ids(chat_id, ids, db=db)
            history = {'messages': messages, 'currentId': chat.current_message_id}

            agent_reply = select(ChatMessage.id).where(
                ChatMessage.chat_id == chat_id, ChatMessage.role == 'assistant', ChatMessage.model_id.like('agent:%')
            )
            if (
                user_message_id in messages
                and not agent_turn
                and await db.scalar(agent_reply.where(ChatMessage.parent_id == user_message_id).limit(1))
            ):
                raise HTTPException(409, 'Use an Agent to regenerate this reply.')
            if agent_turn:
                if not user_message_id or len(assistant_ids) != 1:
                    raise HTTPException(400, 'Agent conversations require a new saved turn.')
                if await ChatMessages.get_unconfirmed_agent_execution(chat_id, db=db) or await db.scalar(
                    agent_reply.where(
                        ChatMessage.id != f'{chat_id}-{assistant_ids[0]}', ChatMessage.done.is_(False)
                    ).limit(1)
                ):
                    raise HTTPException(409, 'This chat has an unfinished agent operation.')
            # An empty reply may be prepared before the request.
            for mid in assistant_ids:
                existing_reply = messages.get(mid)
                if existing_reply and (
                    existing_reply.get('role') != 'assistant'
                    or existing_reply.get('done')
                    or existing_reply.get('content')
                    or existing_reply.get('output')
                    or (existing_reply.get('user_id') or chat.user_id) != user.id
                    or (user_message and existing_reply.get('parentId') != user_message_id)
                ):
                    raise HTTPException(409, 'Message already exists or has an invalid ID.')
            turn = {}
            parent_id = None
            if user_message:
                existing = messages.get(user_message_id)
                if existing and existing.get('role') != 'user':
                    raise HTTPException(403, 'You can only regenerate replies to user messages.')
                parent_id = existing.get('parentId') if existing else user_message.get('parentId')
                if parent_id is not None:
                    messages.update(await ChatMessages.get_messages_map_by_message_ids(chat_id, [parent_id], db=db))
                if parent_id is not None and parent_id not in messages:
                    raise HTTPException(409, 'Parent message no longer exists.')
                message = existing or (
                    dict(user_message)
                    if chat.user_id == user.id
                    else {key: user_message[key] for key in ('content', 'files', 'models') if key in user_message}
                )
                if not existing:
                    message.update(
                        id=user_message_id,
                        parentId=parent_id,
                        role='user',
                        childrenIds=[],
                        timestamp=int(time.time()),
                        user_id=user.id,
                        user={'id': user.id, 'name': user.name},
                    )
                elif 'models' in user_message and (existing.get('user_id') or chat.user_id) == user.id:
                    message = {**existing, 'models': user_message['models']}
                turn[user_message_id] = self.upsert_message_to_history(
                    history, user_message_id, self._clean_null_bytes(message)
                )
            for assistant_message in message_ids:
                mid = assistant_message['message_id']
                turn[mid] = self.upsert_message_to_history(
                    history,
                    mid,
                    {
                        'id': mid,
                        'parentId': user_message_id,
                        'childrenIds': [],
                        'role': 'assistant',
                        'content': '',
                        'done': False,
                        'model': assistant_message['model_id'],
                        'modelIdx': assistant_message.get('modelIdx'),
                        'timestamp': int(time.time()),
                        'user_id': user.id,
                        'meta': assistant_message.get('meta') or {},
                        **({'modelName': assistant_message['modelName']} if assistant_message.get('modelName') else {}),
                    },
                )
            chat.current_message_id = history['currentId']
            chat.updated_at = int(time.time())
            for mid, message in turn.items():
                await ChatMessages.upsert_message(mid, chat_id, message.get('user_id') or chat.user_id, message, db=db)
            if parent_id:
                turn[parent_id] = history['messages'][parent_id]
                if not existing:
                    await ChatMessages.upsert_message(parent_id, chat_id, chat.user_id, turn[parent_id], db=db)
            return {'messages': turn, 'currentId': history['currentId']}

    async def insert_voice_message(self, chat_id: str, user, data: dict, authorize):
        """Insert one actor-authored transcript without accepting a browser history snapshot."""
        from fastapi import HTTPException

        async with self._chat_transaction(chat_id) as (db, chat):
            if not chat or chat.user_id != user.id:
                raise HTTPException(403, 'Only the chat owner can start voice calls.')
            voice_model = await authorize()
            data = self._clean_null_bytes(data)
            data['voice'] = {**data.get('voice', {}), 'model': voice_model}
            history = {
                'messages': await ChatMessages.get_messages_map_by_chat_id(chat_id, db=db) or {},
                'currentId': chat.current_message_id,
            }
            messages = history.setdefault('messages', {})
            message_id = data['id']
            if not message_id or message_id in messages or await db.get(ChatMessage, f'{chat_id}-{message_id}'):
                raise HTTPException(409, 'Message already exists or has an invalid ID.')
            parent_id = data.get('parent_id')
            if parent_id is not None and parent_id not in messages:
                raise HTTPException(409, 'Parent message no longer exists.')

            def branch_ids(tip):
                branch, visited = [], set()
                while tip is not None:
                    if tip in visited or tip not in messages:
                        raise HTTPException(409, 'Voice message branch no longer exists.')
                    visited.add(tip)
                    branch.append(tip)
                    tip = messages[tip].get('parentId')
                return list(reversed(branch))

            branch_id = data.get('branch_id')
            current_id = history.get('currentId')
            branch = branch_ids(branch_id if branch_id is not None else current_id)
            server_branch = branch_ids(current_id)
            # Include backend replies added after the browser selected this branch.
            if branch_id in server_branch:
                branch = server_branch
            if parent_id is not None and parent_id not in branch:
                raise HTTPException(409, 'Voice message parent is outside the selected branch.')
            next_id = None
            if data['role'] == 'assistant' and parent_id in branch:
                index = branch.index(parent_id)
                while index + 1 < len(branch) and messages[branch[index + 1]].get('role') == 'assistant':
                    index += 1
                parent_id = branch[index]
                next_id = branch[index + 1] if index + 1 < len(branch) else None
            message = {
                'id': message_id,
                'parentId': parent_id,
                'childrenIds': [],
                'role': data['role'],
                'content': data['content'],
                'done': True,
                'timestamp': int(time.time()),
                'user_id': user.id,
                'meta': {
                    'voice': data['voice'],
                    'voice_provenance': {'source': 'browser', 'user': {'id': user.id, 'name': user.name}},
                },
            }
            if data['role'] == 'user':
                message['user'] = {'id': user.id, 'name': user.name}
            elif isinstance(data['voice'].get('model'), str):
                message.update(model=data['voice']['model'], modelName=data['voice']['model'], modelIdx=0)
            self.upsert_message_to_history(history, message_id, message)
            if current_id != parent_id:
                history['currentId'] = current_id
            changed_ids = [message_id]
            if parent_id is not None:
                changed_ids.append(parent_id)
            if next_id and messages[next_id].get('role') == 'user':
                next_message = messages[next_id]
                next_row = await db.get(ChatMessage, f'{chat_id}-{next_id}', with_for_update=True)
                author_id = (
                    (next_row.user_id if next_row else None)
                    or next_message.get('user_id')
                    or (next_message.get('user') or {}).get('id')
                    or chat.user_id
                )
                # A delayed spoken answer may splice into the actor's next turn only.
                if author_id == user.id:
                    next_message['parentId'] = message_id
                    message['childrenIds'].append(next_id)
                    messages[parent_id]['childrenIds'] = [
                        child_id for child_id in messages[parent_id]['childrenIds'] if child_id != next_id
                    ]
                    await ChatMessages.upsert_message(
                        next_id, chat_id, user.id, next_message if next_row is None else {'parentId': message_id}, db=db
                    )
                    changed_ids.append(next_id)
            await ChatMessages.upsert_message(message_id, chat_id, user.id, message, db=db)
            if parent_id:
                await ChatMessages.upsert_message(
                    parent_id, chat_id, user.id, {'childrenIds': messages[parent_id]['childrenIds']}, db=db
                )
            chat.current_message_id = history['currentId']
            chat.updated_at = int(time.time())
            return await self._with_history(chat, db), changed_ids

    async def update_voice_message(self, chat_id: str, message_id: str, user, voice: dict) -> ChatModel:
        """Update only the author's speech metadata without changing tool state."""
        from fastapi import HTTPException

        async with self._chat_transaction(chat_id) as (db, chat):
            if not chat or not await self.get_accessible_chat_by_id(
                chat_id, user, db=db, permission='write', chat=chat
            ):
                raise HTTPException(403, 'Chat continuation is not allowed.')
            row = await db.get(ChatMessage, f'{chat_id}-{message_id}', with_for_update=True)
            if row is None or row.chat_id != chat_id:
                raise HTTPException(404, 'Message not found.')
            if (row.user_id or chat.user_id) != user.id:
                raise HTTPException(403, 'You can only update voice metadata on your own messages.')
            meta = row.meta or {}
            previous = meta.get('voice')
            previous = previous if isinstance(previous, dict) else {}
            merged = {**previous, **voice}
            provenance = meta.get('voice_provenance')
            if isinstance(provenance, dict) and provenance.get('source') == 'browser':
                # Speech edits retain the server-selected model for either transcript role.
                if row.role == 'assistant':
                    merged['model'] = row.model_id
                elif 'model' in previous:
                    merged['model'] = previous['model']
            if 'speech' in voice:
                if not isinstance(voice['speech'], list) or not all(isinstance(item, dict) for item in voice['speech']):
                    raise HTTPException(400, 'Invalid voice speech metadata')
                previous_speech = previous.get('speech')
                previous_speech = previous_speech if isinstance(previous_speech, list) else []
                speech = {item.get('item_id'): item for item in previous_speech if isinstance(item, dict)}
                speech.update({item.get('item_id'): item for item in voice['speech']})
                merged['speech'] = list(speech.values())
            if len(JSONCodec.dumps(merged)) > 100000:
                raise HTTPException(400, 'Voice metadata is too large')
            row.meta = {**meta, 'voice': self._clean_null_bytes(merged)}
            chat.updated_at = row.updated_at = int(time.time())
            await db.flush()
            return await self._with_history(chat, db)

    async def upsert_message_to_chat_by_id_and_message_id(
        self, id: str, message_id: str, message: dict, *, touch: bool = True, insert_only: bool = False
    ) -> ChatModel | None:
        if not message.get('content'):
            output_text = get_output_text(message.get('output'))
            if output_text:
                message['content'] = output_text

        message = self._clean_null_bytes(message)
        message_id = self._clean_null_bytes(message_id)

        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                messages = await ChatMessages.get_messages_map_by_message_ids(id, [message_id], db=session)
                is_new = message_id not in messages
                if insert_only and not is_new:
                    return ChatModel.model_validate(chat_item)
                if is_new and message.get('parentId'):
                    messages = await ChatMessages.get_messages_map_by_message_ids(id, [message['parentId']], db=session)
                elif is_new:
                    messages = await ChatMessages.get_messages_map_by_chat_id(id, db=session) or {}
                history = {'messages': messages, 'currentId': chat_item.current_message_id}
                saved_message = self.upsert_message_to_history(history, message_id, message)
                saved_ids = [message_id, saved_message.get('parentId')] if is_new else [message_id]
                for mid in saved_ids:
                    if mid in messages:
                        await ChatMessages.upsert_message(
                            mid, id, messages[mid].get('user_id') or chat_item.user_id, messages[mid], db=session
                        )
                chat_item.current_message_id = history['currentId']

                if touch:
                    chat_item.updated_at = int(time.time())

                updated_chat = ChatModel.model_validate(chat_item)

            return updated_chat
        except Exception:
            return None

    async def delete_message_from_chat_by_id_and_message_id(self, id: str, message_id: str) -> ChatModel | None:
        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                chat = {
                    **(chat_item.chat or {}),
                    'history': {
                        'messages': await ChatMessages.get_messages_map_by_chat_id(id, db=session) or {},
                        'currentId': chat_item.current_message_id,
                    },
                }
                self._repair_chat_current_id(chat)

                history = chat.get('history', {})
                parent_id = ((history.get('messages') or {}).get(message_id) or {}).get('parentId')
                deleted_ids = self.delete_message_from_history(history, message_id)
                await ChatMessages.delete_message_ids_by_chat_id(id, deleted_ids, db=session)
                if not deleted_ids:
                    chat_item.current_message_id = self.get_current_message_id(chat)

                    return ChatModel.model_validate(chat_item).model_copy(update={'chat': chat})

                for mid, message in (history.get('messages') or {}).items():
                    if message.get('parentId') == parent_id or mid == parent_id:
                        await ChatMessages.upsert_message(
                            mid, id, message.get('user_id') or chat_item.user_id, message, db=session
                        )

                chat_item.current_message_id = self.get_current_message_id(chat)
                chat_item.updated_at = int(time.time())

                updated_chat = ChatModel.model_validate(chat_item).model_copy(update={'chat': chat})

            return updated_chat
        except HTTPException:
            raise
        except Exception:
            return None

    async def save_tool_budget_accounting(self, id: str, message_id: str, accounting: dict) -> bool:
        """Atomically save complete batch accounting apart from visible statuses."""
        from open_webui.utils.context_compaction_v2 import branch_messages, digest, tool_accounting_refs_match

        if (
            not isinstance(accounting, dict)
            or not isinstance(accounting.get('model'), str)
            or not accounting['model']
            or accounting.get('branch_id') != message_id
            or not isinstance(accounting.get('recorded_at'), int)
            or accounting['recorded_at'] <= 0
            or not isinstance(accounting.get('source_refs'), list)
            or not accounting['source_refs']
            or not isinstance(accounting.get('last_tool_batch'), dict)
            or digest(accounting['source_refs']) != accounting.get('source_fingerprint')
        ):
            return False
        try:
            async with get_async_db_context() as session:
                if session.bind.dialect.name == 'sqlite':
                    # SQLite SELECT FOR UPDATE is a no-op. Acquire its write lock
                    # before reading so competing snapshots cannot overwrite newer accounting.
                    await session.execute(text('BEGIN IMMEDIATE'))
                chat_item = await session.get(
                    Chat,
                    id,
                    populate_existing=True,
                    with_for_update=session.bind.dialect.name == 'postgresql',
                )
                if chat_item is None:
                    return False
                snapshot = await read_snapshot_in_session(session, id, lock=True)
                chain = branch_messages(snapshot['messages_map'], message_id) if snapshot else []
                if (
                    not chain
                    or [ref.get('id') for ref in accounting['source_refs']] != [message['id'] for message in chain]
                    or not tool_accounting_refs_match(accounting['source_refs'], snapshot['messages_map'])
                ):
                    return False
                message = await session.get(
                    ChatMessage,
                    f'{id}-{message_id}',
                    populate_existing=True,
                    with_for_update=session.bind.dialect.name == 'postgresql',
                )
                if message is None or message.chat_id != id:
                    return False
                meta = dict(message.meta or {})
                entries = dict(meta.get('tool_budget_accounting') or {})
                previous = entries.get(accounting['model']) or {}
                if previous.get('recorded_at', 0) > accounting['recorded_at']:
                    return False
                entries[accounting['model']] = copy.deepcopy(accounting)
                meta['tool_budget_accounting'] = entries
                message.meta = meta
                await session.commit()
                return True
        except Exception:
            log.warning('Unable to persist tool-budget accounting for a saved message', exc_info=True)
            return False

    async def add_message_status_to_chat_by_id_and_message_id(
        self, id: str, message_id: str, status: dict
    ) -> ChatModel | None:
        try:
            status = self._clean_null_bytes(status)
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                message = await session.get(
                    ChatMessage,
                    f'{id}-{message_id}',
                    populate_existing=True,
                    with_for_update=session.bind.dialect.name == 'postgresql',
                )
                if not message or message.chat_id != id:
                    return None
                status_history = list(message.status_history or [])
                operation_id = status.get('operation_id') if status.get('action') == 'tool_result_compaction' else None
                matching = next(
                    (
                        i
                        for i, previous in enumerate(status_history)
                        if operation_id
                        and previous.get('action') == 'tool_result_compaction'
                        and previous.get('operation_id') == operation_id
                        and previous.get('source_message_id') == status.get('source_message_id')
                    ),
                    None,
                )
                if matching is None:
                    status_history.append(status)
                elif not (status_history[matching].get('done') and not status.get('done')):
                    status_history[matching] = {**status_history[matching], **status}
                message.status_history = status_history
                message.updated_at = int(time.time())
                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def add_message_files_by_id_and_message_id(
        self, id: str, message_id: str, files: list[dict]
    ) -> list[dict] | None:
        async with self._chat_transaction(id) as (session, chat_item):
            if chat_item is None:
                return None

            history = {'messages': await ChatMessages.get_messages_map_by_message_ids(id, [message_id], db=session)}

            message_files = []

            if message_id in history.get('messages', {}):
                message_files = history['messages'][message_id].get('files', [])
                message_files = message_files + files
                history['messages'][message_id]['files'] = message_files
                message = history['messages'][message_id]
                await ChatMessages.upsert_message(
                    message_id,
                    id,
                    message.get('user_id') or chat_item.user_id,
                    self._clean_null_bytes(message),
                    db=session,
                )

            chat_item.updated_at = int(time.time())

            return message_files

    async def insert_shared_chat_by_chat_id(self, chat_id: str, db: AsyncSession | None = None) -> ChatModel | None:
        """Create a shared snapshot for a chat. Returns the original chat with share_id set."""
        from open_webui.models.shared_chats import SharedChats

        async with get_async_db_context(db) as session:
            chat = await session.get(Chat, chat_id)
            if not chat:
                return None

            # If already shared, just update the existing snapshot
            if chat.share_id:
                return await self.update_shared_chat_by_chat_id(chat_id, db=session)

            shared = await SharedChats.create(chat_id, chat.user_id, db=session)
            if not shared:
                return None

            # Set share_id on the original chat
            chat.share_id = shared.id
            await session.commit()
            return ChatModel.model_validate(chat)  # return the updated original

    # refresh helper
    async def update_shared_chat_by_chat_id(
        self,
        chat_id: str,
        db: AsyncSession | None = None,
    ) -> ChatModel | None:
        """Refresh the shared snapshot with current chat content."""
        from open_webui.models.shared_chats import SharedChats

        async with get_async_db_context(db) as session:
            record = await session.get(Chat, chat_id)
            if not record or not record.share_id:
                return await self.insert_shared_chat_by_chat_id(chat_id, db=session)
            await SharedChats.update(record.share_id, db=session)
            return ChatModel.model_validate(record)
        # unreachable — context manager above always returns
        return

    async def delete_shared_chat_by_chat_id(self, chat_id: str, db: AsyncSession | None = None) -> bool:
        """Delete shared snapshot for a chat."""
        from open_webui.models.shared_chats import SharedChats

        try:
            return await SharedChats.delete_by_chat_id(chat_id, db=db)
        except Exception:
            return False

    async def unarchive_all_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(user_id=user_id).values(archived=False))
                await session.commit()
                return True
        except Exception:
            return False

    async def update_chat_share_id_by_id(
        self, id: str, share_id: str | None, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.share_id = share_id
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def toggle_chat_pinned_by_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.pinned = not chat.pinned
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def toggle_chat_archive_by_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.archived = not chat.archived
                chat.folder_id = None
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def archive_all_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(user_id=user_id).values(archived=True, folder_id=None))
                await session.commit()
                return True
        except Exception:
            return False

    async def get_archived_chat_list_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at).filter_by(
                user_id=user_id, archived=True
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if filter:
                query_key = filter.get('query')
                if query_key:
                    stmt = stmt.filter(Chat.title.ilike(f'%{query_key}%'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction:
                    if not getattr(Chat, order_by, None):
                        raise ValueError('Invalid order_by field')

                    if direction.lower() == 'asc':
                        stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                    elif direction.lower() == 'desc':
                        stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                    else:
                        raise ValueError('Invalid direction for ordering')
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                    }
                )
                for chat in all_chats
            ]

    async def count_archived_chats_by_user_id(
        self,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> int:
        async with get_async_db_context(db) as session:
            stmt = select(func.count(Chat.id)).filter_by(user_id=user_id, archived=True)
            result = await session.execute(stmt.where(Chat.meta['internal'].as_boolean().is_not(True)))
            return result.scalar() or 0

    async def get_shared_chat_list_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[SharedChatResponse]:
        """Delegate to SharedChats for listing shared chats by user."""
        from open_webui.models.shared_chats import SharedChats

        return await SharedChats.get_by_user_id(user_id, filter=filter, skip=skip, limit=limit, db=db)

    async def get_chat_list_by_user_id(
        self,
        user_id: str,
        include_archived: bool = False,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            if not include_archived:
                stmt = stmt.filter_by(archived=False)

            if filter:
                query_key = filter.get('query')
                if query_key:
                    stmt = stmt.filter(Chat.title.ilike(f'%{query_key}%'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction and getattr(Chat, order_by):
                    if direction.lower() == 'asc':
                        stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                    elif direction.lower() == 'desc':
                        stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                    else:
                        raise ValueError('Invalid direction for ordering')
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_chat_title_id_list_by_user_id(
        self,
        user_id: str,
        status: str = 'active',  # 'active', 'archived' or 'all'
        include_folders: bool = False,
        include_pinned: bool = False,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        skip: int | None = None,
        limit: int | None = None,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(
                Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at, Chat.archived
            ).filter_by(user_id=user_id)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if not include_folders:
                stmt = stmt.filter_by(folder_id=None)

            if not include_pinned:
                stmt = stmt.filter(or_(Chat.pinned == False, Chat.pinned == None))

            if status == 'archived':
                stmt = stmt.filter_by(archived=True)
            elif status != 'all':
                stmt = stmt.filter_by(archived=False)

            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()

            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                        'archived': bool(chat[5]),
                    }
                )
                for chat in all_chats
            ]

    async def get_chat_list_by_chat_ids(
        self,
        chat_ids: list[str],
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter(Chat.id.in_(chat_ids)).filter_by(archived=False)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            all_chats = result.scalars().all()
            return [ChatModel.model_validate(chat) for chat in all_chats]

    async def get_chat_metas_by_chat_ids(
        self,
        chat_ids: list[str],
        include_archived: bool = False,
        db: AsyncSession | None = None,
    ) -> list[dict]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.meta).filter(Chat.id.in_(chat_ids))
            if not include_archived:
                stmt = stmt.filter_by(archived=False)

            result = await session.execute(stmt)
            return [meta for meta in result.scalars().all() if isinstance(meta, dict)]

    async def get_owner_ids_by_chat_ids(self, chat_ids: list[str], db: AsyncSession | None = None) -> dict[str, str]:
        if not chat_ids:
            return {}
        async with get_async_db_context(db) as session:
            result = await session.execute(select(Chat.id, Chat.user_id).filter(Chat.id.in_(chat_ids)))
            return dict(result.all())

    async def get_chats_by_model_id(
        self,
        model_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> dict:
        from open_webui.models.users import User

        async with get_async_db_context(db) as session:
            chat_ids = (
                select(ChatMessage.chat_id).filter(ChatMessage.model_id == model_id).group_by(ChatMessage.chat_id)
            )

            if filter:
                if filter.get('start_date'):
                    chat_ids = chat_ids.filter(ChatMessage.created_at >= filter.get('start_date'))
                if filter.get('end_date'):
                    chat_ids = chat_ids.filter(ChatMessage.created_at <= filter.get('end_date'))
                if filter.get('group_id'):
                    from open_webui.models.groups import group_user_memberships

                    group_users = select(group_user_memberships([filter['group_id']], True).c.user_id).scalar_subquery()
                    chat_ids = chat_ids.filter(ChatMessage.user_id.in_(group_users))

            chat_ids = chat_ids.subquery()

            stmt = (
                select(Chat.id, Chat.user_id, Chat.title, Chat.updated_at, User.name.label('user_name'))
                .join(chat_ids, chat_ids.c.chat_id == Chat.id)
                .outerjoin(User, User.id == Chat.user_id)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )

            order_by = filter.get('order_by') if filter else None
            direction = filter.get('direction') if filter else None
            is_asc = direction == 'asc'

            if order_by == 'title':
                primary_sort = Chat.title.asc() if is_asc else Chat.title.desc()
            elif order_by == 'user_name':
                primary_sort = User.name.asc() if is_asc else User.name.desc()
            else:
                primary_sort = Chat.updated_at.asc() if is_asc else Chat.updated_at.desc()

            stmt = stmt.order_by(primary_sort, Chat.id.asc())

            count_result = await session.execute(select(func.count()).select_from(stmt.subquery()))
            total = count_result.scalar()

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            return {
                'items': [
                    {
                        'chat_id': chat.id,
                        'user_id': chat.user_id,
                        'user_name': chat.user_name,
                        'first_message': chat.title,
                        'updated_at': chat.updated_at,
                    }
                    for chat in result.all()
                ],
                'total': total,
            }

    # retrieve conversation
    async def get_chat_by_id(
        self,
        id: str,
        db: AsyncSession | None = None,
    ) -> ChatModel | None:
        """Fetch a chat by PK, auto-sanitizing null bytes on read."""
        try:
            async with get_async_db_context(db) as session:
                chat_item = await session.get(Chat, id)
                if chat_item is None:
                    return None

                model = await self._with_history(chat_item, db=session)
                model.chat = self._clean_null_bytes(model.chat)
                self._repair_chat_current_id(model.chat)
                return model

        except Exception:
            return None

    async def get_chat_metadata_by_id(self, id: str) -> Row | None:
        """
        Fetch a chat's row columns without its messages, which live in chat_message rows.
        """
        try:
            async with get_async_db_context() as session:
                result = await session.execute(
                    select(
                        Chat.id,
                        Chat.user_id,
                        Chat.chat,
                        Chat.meta,
                        Chat.variables,
                        Chat.folder_id,
                        Chat.current_message_id,
                    ).filter_by(id=id)
                )
                return result.first()
        except Exception:
            return None

    async def get_chat_by_share_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        """Look up a shared chat snapshot by its share token."""
        from open_webui.models.shared_chats import SharedChats

        try:
            shared = await SharedChats.get_by_id(id, db=db)
            if shared:
                # Citation numbering is immutable for this saved source. Never accept it from a client blob.
                async with get_async_db_context(db) as session:
                    scope = await session.scalar(
                        select(Chat.meta['citation_scope'].as_string()).where(Chat.id == shared.chat_id)
                    )
                return ChatModel(
                    id=shared.id,
                    meta={'citation_scope': 'branch'} if scope == 'branch' else {},
                    user_id=shared.user_id,
                    title=shared.title,
                    chat={**copy_chat_without_context_state(shared.chat), 'share_mode': shared.chat.get('share_mode')},
                    created_at=shared.created_at,
                    updated_at=shared.updated_at,
                    share_id=shared.id,
                )
            return None
        except Exception:
            return None

    async def get_chat_by_id_and_user_id(
        self, id: str, user_id: str, where: ColumnElement[bool] | None = None, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                stmt = select(Chat).filter_by(id=id, user_id=user_id)
                if where is not None:
                    stmt = stmt.filter(where)
                result = await session.execute(stmt)
                chat = result.scalars().first()
                if not chat:
                    return None

                model = await self._with_history(chat, db=session)
                model.chat = self._clean_null_bytes(model.chat)
                self._repair_chat_current_id(model.chat)
                return model

        except Exception:
            return None

    async def get_accessible_chat_by_id(
        self,
        id: str,
        user,
        db: AsyncSession | None = None,
        *,
        permission: Literal['read', 'write'] = 'read',
        chat: Chat | ChatModel | None = None,
    ) -> ChatModel | None:
        if user.role not in {'user', 'admin'}:
            return None
        chat = chat if chat is not None else await self.get_chat_by_id(id, db=db)
        if chat and await self.has_chat_access(id, user, db=db, permission=permission, chat=chat):
            return ChatModel.model_validate(chat)
        return None

    async def has_chat_access(
        self,
        id: str,
        user,
        db: AsyncSession | None = None,
        *,
        permission: Literal['read', 'write'] = 'read',
        chat: Chat | ChatModel | Row | None = None,
    ) -> bool:
        if user.role not in {'user', 'admin'}:
            return False
        if chat is None:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(Chat.user_id, Chat.meta, Chat.folder_id).filter_by(id=id))
                chat = result.first()
        if not chat:
            return False
        if chat.user_id == user.id or user.role == 'admin' and permission == 'read' and ENABLE_ADMIN_CHAT_ACCESS:
            return True
        from open_webui.models.shared_chats import SharedChats

        share_mode = await SharedChats.get_share_mode_by_chat_id(id, db=db)
        if share_mode == 'continue' and await AccessGrants.has_access(
            user_id=user.id, resource_type='shared_chat', resource_id=id, permission='read', db=db
        ):
            return True
        if chat.folder_id:
            from open_webui.utils.access_control.folders import has_folder_access

            folder = await Folders.get_folder_by_id(chat.folder_id, db=db)
            if (
                folder
                and (permission == 'read' or (folder.data or {}).get('share_mode') == 'continue')
                and await has_folder_access(user.id, folder, permission, db)
            ):
                return True
        # A copied automation_id is not a grant. Older run chats predate the bound creation marker.
        automation_id = (chat.meta or {}).get('automation_id')
        if isinstance(automation_id, str) and automation_id and permission == 'read':
            from open_webui.models.automations import Automations
            from open_webui.utils.access_control.automations import has_automation_access

            if chat.meta.get('automation_chat_id') != id:
                async with get_async_db_context(db) as session:
                    if not await session.scalar(
                        select(AutomationRun.id).filter_by(automation_id=automation_id, chat_id=id).limit(1)
                    ):
                        return False
            automation = await Automations.get_by_id(automation_id, db=db)
            # Admin chat access was checked above. Automation management alone cannot reveal chats.
            reader = SimpleNamespace(id=user.id, role='user') if user.role == 'admin' else user
            if (
                automation
                and automation.user_id == chat.user_id
                and await has_automation_access(reader, automation, 'read', db=db)
            ):
                return True
        return False

    async def filter_run_ids_by_user_id(self, chat, user_id: str, run_ids: list[str]) -> list[str]:
        if not run_ids:
            return []
        actors = {
            ((m.get('meta') or {}).get('run_id') or (m.get('meta') or {}).get('task_id')): m.get('user_id')
            or chat.user_id
            for m in (chat.chat.get('history', {}).get('messages') or {}).values()
        }
        return [run_id for run_id in run_ids if actors.get(run_id, chat.user_id) == user_id]

    async def filter_task_ids_by_user_id(self, chat, user_id, task_ids):
        return await self.filter_run_ids_by_user_id(chat, user_id, task_ids)

    async def is_reply_author(self, chat_id: str, message_id: str, actor_id: str) -> bool:
        """Check interaction ownership without reading message content or other chat history."""
        if not message_id or not actor_id:
            return False
        async with get_async_db_context() as db:
            author = await db.scalar(
                select(func.coalesce(ChatMessage.user_id, Chat.user_id))
                .join(Chat, Chat.id == ChatMessage.chat_id)
                .where(
                    ChatMessage.chat_id == chat_id,
                    ChatMessage.id == f'{chat_id}-{message_id}',
                    ChatMessage.role == 'assistant',
                )
            )
            return author == actor_id

    async def is_chat_owner(self, id: str, user_id: str, db: AsyncSession | None = None) -> bool:
        """
        Lightweight ownership check — uses EXISTS subquery instead of loading
        the full Chat row (which includes the potentially large JSON blob).
        """
        try:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(exists().where(and_(Chat.id == id, Chat.user_id == user_id))))
                return result.scalar()
        except Exception:
            return False

    async def get_chat_folder_id(self, id: str, user_id: str, db: AsyncSession | None = None) -> str | None:
        """
        Fetch only the folder_id column for a chat, without loading the full
        JSON blob. Returns None if chat doesn't exist or doesn't belong to user.
        """
        try:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(Chat.folder_id).filter_by(id=id, user_id=user_id))
                row = result.first()
                return row[0] if row else None
        except Exception:
            return None

    async def count_unread_by_folder_ids(
        self,
        user_id: str,
        folder_ids: list[str],
        db: AsyncSession | None = None,
    ) -> dict[str, int]:
        """Count unread or approval-pending chats for folder notification badges."""
        if not folder_ids:
            return {}

        unfinished_assistant = (
            select(ChatMessage.id)
            .where(ChatMessage.chat_id == Chat.id)
            .where(ChatMessage.role == 'assistant')
            .where(ChatMessage.done.is_(False))
            .exists()
        )

        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.folder_id, func.count(Chat.id))
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    Chat.updated_at > func.coalesce(Chat.last_read_at, 0),
                    ~unfinished_assistant,
                )
                .group_by(Chat.folder_id)
            )
            counts = {folder_id: count for folder_id, count in result.all() if folder_id}
            result = await session.execute(
                select(Chat.folder_id, Chat.id, ChatMessage.output)
                .join(ChatMessage, ChatMessage.chat_id == Chat.id)
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    ChatMessage.role == 'assistant',
                    ChatMessage.done.is_(False),
                )
            )
            # Unfinished chats are excluded above; count each approval-pending chat once.
            pending_chats = {
                (folder_id, chat_id) for folder_id, chat_id, output in result.all() if has_pending_tool_approval(output)
            }
            for folder_id, _ in pending_chats:
                counts[folder_id] = counts.get(folder_id, 0) + 1
            return counts

    async def get_in_progress_chats(
        self, user_id: str, folder_ids: list[str], db: AsyncSession | None = None
    ) -> dict[str, tuple[str, bool, int]]:
        """Chats with a reply in progress: their folder, whether it waits for an approval or answer, and when they changed."""
        if not folder_ids:
            return {}
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.id, Chat.folder_id, Chat.updated_at, ChatMessage.output)
                .join(ChatMessage, ChatMessage.chat_id == Chat.id)
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    Chat.meta['internal'].as_boolean().is_not(True),
                    ChatMessage.role == 'assistant',
                    ChatMessage.done.is_(False),
                )
            )
            in_progress_chats: dict[str, tuple[str, bool, int]] = {}
            for chat_id, folder_id, updated_at, output in result.all():
                waiting = in_progress_chats.get(chat_id, (folder_id, False, 0))[1]
                in_progress_chats[chat_id] = (folder_id, waiting or has_pending_tool_approval(output), updated_at)
            return in_progress_chats

    async def get_chats(self, skip: int = 0, limit: int = 50, db: AsyncSession | None = None) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            all_chats = result.scalars().all()
            return await self._with_histories(all_chats, db=session)

    async def get_user_usage_chat_stats(self, user_id: str, db: AsyncSession | None = None) -> dict:
        async with get_async_db_context(db) as session:
            chat_filter = (Chat.user_id == user_id, Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(select(func.count(Chat.id).label('total_chats')).where(*chat_filter))
            total_chats = int(result.scalar() or 0)

            messages_stmt = (
                select(ChatMessage.chat_id, ChatMessage.created_at)
                .join(Chat, Chat.id == ChatMessage.chat_id)
                .where(*chat_filter, ChatMessage.created_at.isnot(None))
                .order_by(ChatMessage.chat_id, ChatMessage.created_at.asc())
            )
            messages_result = await session.execute(messages_stmt)
            last_message_at_by_chat: dict[str, int] = {}
            active_seconds_by_chat: dict[str, int] = {}

            for chat_id, created_at in messages_result.all():
                timestamp = int(created_at / 1000) if created_at > 10_000_000_000 else int(created_at)
                last_message_at = last_message_at_by_chat.get(chat_id)
                if last_message_at is not None:
                    delta = timestamp - last_message_at
                    if 0 < delta <= ACTIVE_CHAT_GAP_SECONDS:
                        active_seconds_by_chat[chat_id] = active_seconds_by_chat.get(chat_id, 0) + delta
                last_message_at_by_chat[chat_id] = timestamp

            return {
                'total_chats': total_chats,
                'longest_chat_seconds': max(active_seconds_by_chat.values(), default=0),
            }

    # list user conversations
    async def get_chats_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int | None = None,
        limit: int | None = None,
        db: AsyncSession | None = None,
    ) -> ChatListResponse:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter_by(user_id=user_id)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if filter:
                if filter.get('updated_at'):
                    stmt = stmt.filter(Chat.updated_at > filter.get('updated_at'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction:
                    if hasattr(Chat, order_by):
                        if direction.lower() == 'asc':
                            stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                        elif direction.lower() == 'desc':
                            stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                else:
                    stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            count_result = await session.execute(select(func.count()).select_from(stmt.subquery()))
            total = count_result.scalar()

            if skip is not None:
                stmt = stmt.offset(skip)
            if limit is not None:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.scalars().all()

            return ChatListResponse(
                **{
                    'items': await self._with_histories(all_chats, db=session),
                    'total': total,
                }
            )

    # list pinned chats
    async def get_pinned_chats_by_user_id(
        self, user_id: str, db: AsyncSession | None = None
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id, pinned=True, archived=False
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_archived_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter_by(user_id=user_id, archived=True)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            return await self._with_histories(result.scalars().all(), db=session)

    # search user conversations
    async def get_chats_by_user_id_and_search_text(  # noqa: C901
        self,
        user_id: str,
        search_text: str,
        include_archived: bool = False,
        skip: int = 0,
        limit: int = 60,
        where: ColumnElement[bool] | None = None,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        """
        Search chats without loading their bodies, with pagination applied in SQL.
        where adds a condition the chats must also meet.
        """
        search_text = sanitize_text_for_db(search_text).lower().strip()

        if not search_text and where is None:
            return await self.get_chat_list_by_user_id(
                user_id, include_archived, filter={}, skip=skip, limit=limit, db=db
            )

        search_text_words = search_text.split()

        # search_text might contain 'tag:tag_name' format so we need to extract the tag_name
        tag_ids = [
            word.replace('tag:', '').replace(' ', '_').lower() for word in search_text_words if word.startswith('tag:')
        ]

        # Extract folder names
        folder_names = [word.replace('folder:', '') for word in search_text_words if word.startswith('folder:')]
        folders = await Folders.search_folders_by_names(user_id, folder_names)
        folder_ids = [folder.id for folder in folders]

        is_pinned = None
        if 'pinned:true' in search_text_words:
            is_pinned = True
        elif 'pinned:false' in search_text_words:
            is_pinned = False

        is_archived = None
        if 'archived:true' in search_text_words:
            is_archived = True
        elif 'archived:false' in search_text_words:
            is_archived = False

        is_shared = None
        if 'shared:true' in search_text_words:
            is_shared = True
        elif 'shared:false' in search_text_words:
            is_shared = False

        search_text_words = [word for word in search_text_words if not word.startswith(CHAT_SEARCH_FILTER_PREFIXES)]

        phrase_query = ' '.join(search_text_words).strip()
        # A single-word query is already fully covered by the phrase match
        search_terms = [term for term in chat_search_terms(phrase_query) if term != phrase_query]

        async with get_async_db_context(db) as session:
            stmt = select(
                Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at, Chat.archived
            ).filter(Chat.user_id == user_id)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if is_archived is not None:
                stmt = stmt.filter(Chat.archived == is_archived)
            elif not include_archived:
                stmt = stmt.filter(Chat.archived == False)

            if is_pinned is not None:
                stmt = stmt.filter(Chat.pinned == is_pinned)

            if is_shared is not None:
                if is_shared:
                    stmt = stmt.filter(Chat.share_id.isnot(None))
                else:
                    stmt = stmt.filter(Chat.share_id.is_(None))

            if folder_names:
                stmt = stmt.filter(Chat.folder_id.in_(folder_ids))
            if where is not None:
                stmt = stmt.filter(where)

            # Check if the database dialect is either 'sqlite' or 'postgresql'
            bind = await session.connection()
            dialect_name = bind.dialect.name

            search_params = {}
            exact_match_clause = None
            if phrase_query:
                exact_match_clause = or_(
                    Chat.title.ilike(bindparam('phrase_title_key')),
                    text(chat_search_message_content_match_sql(dialect_name, 'phrase_content_key')),
                )
                search_params.update(
                    {
                        'phrase_title_key': f'%{phrase_query}%',
                        'phrase_content_key': phrase_query,
                    }
                )

                term_clauses = []
                for term_idx, term in enumerate(search_terms):
                    title_key = f'term_title_key_{term_idx}'
                    content_key = f'term_content_key_{term_idx}'
                    term_clauses.append(
                        or_(
                            Chat.title.ilike(bindparam(title_key)),
                            text(chat_search_message_content_match_sql(dialect_name, content_key)),
                        )
                    )
                    search_params[title_key] = f'%{term}%'
                    search_params[content_key] = term

                if term_clauses:
                    stmt = stmt.filter(or_(exact_match_clause, and_(*term_clauses)))
                else:
                    stmt = stmt.filter(exact_match_clause)

            # Every tag must match, unless 'none' asks for untagged chats.
            for tag_id in ['none'] if 'none' in tag_ids else tag_ids:
                stmt = stmt.filter(resource_tag_filter('chat', Chat.id, [tag_id]))

            if dialect_name == 'postgresql':
                # Safety filter: JSON field must not contain \u0000
                stmt = stmt.filter(text("Chat.chat::text NOT LIKE '%\\\\u0000%'"))

                # Safety filter: title must not contain actual null bytes
                stmt = stmt.filter(text("Chat.title::text NOT LIKE '%\\x00%'"))

            if exact_match_clause is not None:
                stmt = stmt.order_by(case((exact_match_clause, 0), else_=1), Chat.updated_at.desc(), Chat.id)
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if search_params:
                stmt = stmt.params(**search_params)

            # Perform pagination at the SQL level
            stmt = stmt.offset(skip).limit(limit)
            try:
                result = await session.execute(stmt)
            except DBAPIError as e:
                # PostgreSQL can't read \u0000 out of json; rows stored before writes stripped it get cleaned once.
                if getattr(e.orig, 'sqlstate', None) != '22P05':
                    raise
                log.warning('Stripping \\u0000 from stored JSON so chat search can read it')
                await session.rollback()
                await strip_nul_from_json(session)
                result = await session.execute(stmt)
            all_chats = result.mappings().all()

            log.debug('The number of chats: %s', len(all_chats))

            # Validate and return chats
            return [ChatTitleIdResponse.model_validate(chat) for chat in all_chats]

    @staticmethod
    async def _search_bodies(session: AsyncSession, *conditions: ColumnElement[bool]) -> dict[str, dict]:
        """Message contents of the matching chats, in the shape ``chat_search_snippet`` reads."""
        result = await session.execute(
            select(ChatMessage.chat_id, ChatMessage.created_at, ChatMessage.id, ChatMessage.content)
            .join(Chat, Chat.id == ChatMessage.chat_id)
            .where(*conditions)
        )
        bodies = {}
        for row in sorted(result.all(), key=lambda row: (row.created_at or 0, row.id)):
            bodies.setdefault(row.chat_id, {'messages': []})['messages'].append({'content': row.content})
        return bodies

    async def get_chat_search_snippets(
        self, ids: list[str], user_id: str, search_text: str, db: AsyncSession | None = None
    ) -> dict[str, str | None]:
        if not ids or not chat_search_content_query(search_text):
            return {}
        async with get_async_db_context(db) as session:
            bodies = await self._search_bodies(session, Chat.id.in_(ids), Chat.user_id == user_id)
            return {id: chat_search_snippet(body, search_text) for id, body in bodies.items()}

    async def get_chats_by_folder_id_and_user_id(
        self,
        folder_id: str,
        user_id: str,
        skip: int = 0,
        limit: int = 60,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at)
                .filter_by(folder_id=folder_id, user_id=user_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_all_chats_by_folder_id(
        self,
        folder_id: str,
        skip: int = 0,
        limit: int = 60,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        unread_for_user_id: str | None = None,
        db: AsyncSession | None = None,
    ) -> list[dict]:
        """Get chats in a folder across ALL users. Returns dicts with user_id."""
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat.id, Chat.title, Chat.user_id, Chat.updated_at, Chat.created_at, Chat.last_read_at)
                .filter_by(folder_id=folder_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir, unread_for_user_id))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                {
                    'id': chat[0],
                    'title': chat[1],
                    'user_id': chat[2],
                    'updated_at': chat[3],
                    'created_at': chat[4],
                    'last_read_at': chat[5],
                }
                for chat in all_chats
            ]

    async def get_participant_ids_by_chat_ids(
        self, chat_ids: list[str], db: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        participants: dict[str, list[str]] = {chat_id: [] for chat_id in chat_ids}
        if not chat_ids:
            return participants

        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(ChatMessage.chat_id, ChatMessage.user_id)
                .where(
                    ChatMessage.chat_id.in_(chat_ids), ChatMessage.role == 'user', func.trim(ChatMessage.user_id) != ''
                )
                .distinct()
                .order_by(ChatMessage.chat_id, ChatMessage.user_id)
            )
            for chat_id, author_id in result.all():
                participants[chat_id].append(author_id)
        return participants

    def _folder_chat_conditions(
        self,
        folder_id: str,
        dialect_name: str,
        search: str = '',
        tag_ids: list[str] | None = None,
        status_ids: list[str] | None = None,
        valid_status_ids: tuple[str, ...] = (),
        priority_ids: list[str] | None = None,
    ) -> list:
        conditions = [
            Chat.folder_id == folder_id,
            Chat.archived.is_(False),
            Chat.meta['internal'].as_boolean().is_not(True),
        ]

        # Same matching as the sidebar search: the phrase, or every term.
        phrase = chat_search_content_query(search)
        if phrase:

            def match(key: str, value: str):
                return or_(
                    Chat.title.ilike(f'%{value}%'),
                    text(chat_search_message_content_match_sql(dialect_name, key)).bindparams(**{key: value}),
                )

            terms = [term for term in chat_search_terms(phrase) if term != phrase]
            phrase_match = match('folder_phrase', phrase)
            conditions.append(
                or_(phrase_match, and_(*[match(f'folder_term_{i}', term) for i, term in enumerate(terms)]))
                if terms
                else phrase_match
            )

        # 'none' means untagged, as in the sidebar search's tag:none.
        if tag_ids:
            conditions.append(resource_tag_filter('chat', Chat.id, tag_ids))

        # 'not_started' was the default status's earlier name.
        status_ids = {NO_FOLDER_STATUS if value == 'not_started' else value for value in status_ids or []}
        if status_ids:
            stored = Chat.meta['folder_status'].as_string()
            named = sorted(status_ids - {NO_FOLDER_STATUS})
            matches = [stored.in_(named)] if named else []
            if NO_FOLDER_STATUS in status_ids:
                # Unknown or deleted statuses read as no status.
                matches.append(or_(stored.is_(None), stored.not_in(list(valid_status_ids))))
            conditions.append(or_(*matches))

        priority_ids = set(priority_ids or [])
        if priority_ids:
            stored = Chat.meta['folder_priority'].as_string()
            named = sorted(priority_ids & set(FOLDER_PRIORITIES))
            matches = [stored.in_(named)] if named else []
            if NO_FOLDER_PRIORITY in priority_ids:
                matches.append(or_(stored.is_(None), stored.not_in(list(FOLDER_PRIORITIES))))
            conditions.append(or_(*matches))
        return conditions

    async def get_folder_chat_page(
        self,
        folder_id: str,
        user_id: str,
        skip: int = 0,
        limit: int = 50,
        search: str = '',
        tag_ids: list[str] | None = None,
        status_ids: list[str] | None = None,
        valid_status_ids: tuple[str, ...] = (),
        priority_ids: list[str] | None = None,
        user_ids: list[str] | None = None,
        activity: str | None = None,
        updated_at_gte: int | None = None,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        redis=None,
        db: AsyncSession | None = None,
    ) -> tuple[list[dict], int]:
        """A page of a folder's chats for the list and board views, filtered before paging."""
        async with get_async_db_context(db) as session:
            dialect_name = (await session.connection()).dialect.name
            conditions = self._folder_chat_conditions(
                folder_id, dialect_name, search, tag_ids, status_ids, valid_status_ids, priority_ids
            )

            if user_ids:
                # Participants come from message history, so match them over this folder's chats.
                wanted = set(user_ids)
                rows = (await session.execute(select(Chat.id, Chat.user_id).where(*conditions))).all()
                authors = await self.get_participant_ids_by_chat_ids([row[0] for row in rows], db=session)
                conditions.append(
                    Chat.id.in_(
                        [
                            chat_id
                            for chat_id, owner in rows
                            if owner in wanted or wanted.intersection(authors.get(chat_id, ()))
                        ]
                    )
                )

            if updated_at_gte is not None:
                conditions.append(Chat.updated_at >= updated_at_gte)

            if activity:
                # Same precedence as the sidebar markers: approval > generating > unread.
                unfinished = (
                    await session.execute(
                        select(ChatMessage.chat_id, ChatMessage.output)
                        .join(Chat, Chat.id == ChatMessage.chat_id)
                        .where(*conditions, ChatMessage.role == 'assistant', ChatMessage.done.is_(False))
                    )
                ).all()
                pending_ids = {chat_id for chat_id, output in unfinished if has_pending_tool_approval(output)}
                if activity == 'waiting_for_approval':
                    conditions.append(Chat.id.in_(pending_ids))
                else:
                    active_ids = {
                        chat_id for chat_id in {row[0] for row in unfinished} if await has_active_runs(redis, chat_id)
                    }
                    if activity == 'generating':
                        conditions.append(Chat.id.in_(active_ids - pending_ids))
                    elif activity == 'unread':
                        conditions.extend(
                            [
                                Chat.user_id == user_id,
                                or_(
                                    Chat.last_read_at.is_(None),
                                    Chat.last_read_at == 0,
                                    Chat.updated_at > Chat.last_read_at,
                                ),
                                Chat.id.not_in(active_ids | pending_ids),
                            ]
                        )
                    elif activity == 'idle':
                        # Everything the other three leave out.
                        conditions.extend(
                            [
                                Chat.id.not_in(active_ids | pending_ids),
                                or_(
                                    Chat.user_id != user_id,
                                    and_(
                                        Chat.last_read_at.is_not(None),
                                        Chat.last_read_at != 0,
                                        Chat.updated_at <= Chat.last_read_at,
                                    ),
                                ),
                            ]
                        )

            total = (await session.execute(select(func.count(Chat.id)).where(*conditions))).scalar_one()
            rows = (
                (
                    await session.execute(
                        select(
                            Chat.id,
                            Chat.title,
                            Chat.user_id,
                            Chat.updated_at,
                            Chat.created_at,
                            Chat.last_read_at,
                            Chat.meta,
                        )
                        .where(*conditions)
                        .order_by(*chat_list_order(sort_by, sort_dir, user_id))
                        .offset(skip)
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )

            tags = await Tags.get_tags_by_resources('chat', [row['id'] for row in rows], db=session)

            bodies = {}
            if chat_search_content_query(search) and rows:
                bodies = await self._search_bodies(session, Chat.id.in_([row['id'] for row in rows]))

        terms = chat_search_content_query(search).split()
        chats = []
        for row in rows:
            chat = dict(row)
            meta = chat.pop('meta') or {}
            chat['tags'] = tags.get(chat['id'], [])
            status = meta.get('folder_status')
            chat['status'] = status if status in valid_status_ids else None
            chat['status_since'] = folder_status_since(meta, chat['status'])
            # For the time-in-status tooltip: when the current stretch began, and earlier
            # time per status (statuses the folder no longer has are left out).
            chat['status_entered_at'] = _as_seconds(meta.get('folder_status_at')) if chat['status'] else None
            chat['status_durations'] = {
                key: seconds
                for key, value in (meta.get('folder_status_durations') or {}).items()
                if key in valid_status_ids and (seconds := _as_seconds(value))
            }
            priority = meta.get('folder_priority')
            chat['priority'] = priority if priority in FOLDER_PRIORITIES else None
            chat['automation_id'] = meta.get('automation_id')
            # Only explain matches the title doesn't already show.
            chat['search_snippet'] = (
                chat_search_snippet(bodies.get(chat['id']) or {}, search)
                if terms and not all(term in chat['title'].lower() for term in terms)
                else None
            )
            chats.append(chat)
        return chats, total

    async def get_participant_counts_by_folder_id(
        self, folder_id: str, db: AsyncSession | None = None
    ) -> dict[str, int]:
        """How many of a folder's chats each person owns or wrote in."""
        async with get_async_db_context(db) as session:
            dialect_name = (await session.connection()).dialect.name
            rows = (
                await session.execute(
                    select(Chat.id, Chat.user_id).where(*self._folder_chat_conditions(folder_id, dialect_name))
                )
            ).all()
            authors = await self.get_participant_ids_by_chat_ids([row[0] for row in rows], db=session)
        counts: dict[str, int] = {}
        for chat_id, owner in rows:
            for participant_id in {owner, *authors.get(chat_id, ())}:
                counts[participant_id] = counts.get(participant_id, 0) + 1
        return counts

    async def get_tag_counts_by_folder_id(self, folder_id: str, db: AsyncSession | None = None) -> list[dict]:
        """Tags used in a folder with chat counts, aggregated in SQL without loading chats."""
        chat_ids = select(Chat.id).where(
            Chat.folder_id == folder_id,
            Chat.archived.is_(False),
            Chat.meta['internal'].as_boolean().is_not(True),
        )
        return await Tags.get_tag_counts('chat', chat_ids, db=db)

    async def update_chat_folder_status_by_id(
        self, id: str, folder_id: str, user_id: str | None, status: str | None, db: AsyncSession | None = None
    ) -> bool:
        """Set (or with None, clear) a chat's folder status, banking the time spent in its previous one.

        Time adds up per status, so moving away and coming back doesn't reset it.
        A user_id limits this to that user's chats; None allows any chat in the folder.
        """
        async with get_async_db_context(db) as session:
            row = (
                await session.execute(
                    select(Chat.meta).filter_by(id=id, folder_id=folder_id, **({'user_id': user_id} if user_id else {}))
                )
            ).one_or_none()
            if row is None:
                return False
            meta = dict(row[0] or {})
            previous = meta.get('folder_status')
            if previous == status:
                return True  # Same status: keep its clock running.
            now = int(time.time())
            started = _as_seconds(meta.get('folder_status_at'))
            durations = dict(meta.get('folder_status_durations') or {})
            if previous and previous != 'none' and started is not None:  # 'none' was stored by older builds
                durations[previous] = (_as_seconds(durations.get(previous)) or 0) + max(0, now - started)
            await session.execute(
                update(Chat)
                .filter_by(id=id)
                .values(
                    meta={
                        # No status means no stored status, like chats that never had one.
                        **{
                            key: value
                            for key, value in meta.items()
                            if key not in ('folder_status', 'folder_status_at')
                        },
                        **({'folder_status': status, 'folder_status_at': now} if status is not None else {}),
                        'folder_status_durations': durations,
                    }
                )
            )
            await session.commit()
            return True

    async def update_chat_folder_priority_by_id(
        self, id: str, folder_id: str, user_id: str | None, priority: str | None, db: AsyncSession | None = None
    ) -> bool:
        """Set (or with None, clear) a chat's priority in its folder.

        A user_id limits this to that user's chats; None allows any chat in the folder.
        """
        async with get_async_db_context(db) as session:
            row = (
                await session.execute(
                    select(Chat.meta).filter_by(id=id, folder_id=folder_id, **({'user_id': user_id} if user_id else {}))
                )
            ).one_or_none()
            if row is None:
                return False
            meta = {key: value for key, value in (row[0] or {}).items() if key != 'folder_priority'}
            if priority is not None:
                meta['folder_priority'] = priority
            await session.execute(update(Chat).filter_by(id=id).values(meta=meta))
            await session.commit()
            return True

    async def count_all_chats_by_folder_id(
        self,
        folder_id: str,
        db: AsyncSession | None = None,
    ) -> int:
        async with get_async_db_context(db) as session:
            stmt = (
                select(func.count(Chat.id))
                .filter_by(folder_id=folder_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def get_chats_by_folder_ids_and_user_id(
        self, folder_ids: list[str], user_id: str, db: AsyncSession | None = None
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat)
                .filter(Chat.folder_id.in_(folder_ids), Chat.user_id == user_id)
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
                .order_by(Chat.updated_at.desc())
            )

            result = await session.execute(stmt)
            all_chats = result.scalars().all()
            return await self._with_histories(all_chats, db=session)

    async def update_chat_folder_id_by_id_and_user_id(
        self, id: str, user_id: str, folder_id: str, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.folder_id = folder_id
                if chat.user_id == user_id:
                    chat.pinned = False
                if folder_id is not None:
                    # Folder listings only show unarchived chats, so moving an archived
                    # chat into a folder would otherwise have no visible effect: the chat
                    # stays in the archived list and never appears in the folder.
                    chat.archived = False
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def get_chat_list_by_user_id_and_tag_name(
        self,
        user_id: str,
        tag_name: str,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            stmt = stmt.filter(resource_tag_filter('chat', Chat.id, [get_tag_id(tag_name)]))
            stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def count_chats_by_folder_ids_and_user_id(
        self, folder_ids: list[str], user_id: str, db: AsyncSession | None = None
    ) -> int:
        if not folder_ids:
            return 0

        async with get_async_db_context(db) as session:
            stmt = select(func.count(Chat.id)).filter(Chat.user_id == user_id, Chat.folder_id.in_(folder_ids))
            result = await session.execute(stmt.where(Chat.meta['internal'].as_boolean().is_not(True)))
            count = result.scalar()

            log.info("Count of chats for folders '%s': %s", folder_ids, count)
            return count

    async def _delete_chats(self, session, chat_ids, *, expected_ids=None):
        from open_webui.models.chat_messages import ChatMessages
        from open_webui.models.shared_chats import SharedChat as SharedChatTable

        chat_ids = await ChatMessages.lock_for_deletion(session, chat_ids, expected_ids=expected_ids)
        # A later promotion can legitimately reuse the same deterministic ID.
        # Remove its previous sharing rights in the transaction with the chat.
        await session.execute(
            delete(AccessGrant).where(AccessGrant.resource_type == 'shared_chat', AccessGrant.resource_id.in_(chat_ids))
        )
        recipients = await delete_resource_comments('chat', chat_ids, db=session)
        await delete_resource_tags('chat', chat_ids, session)
        await session.execute(update(AutomationRun).where(AutomationRun.chat_id.in_(chat_ids)).values(chat_id=None))
        for model in (
            ChatFile,
            ChatMessage,
            ChatToolResultSelection,
            ChatToolResultContext,
            ChatToolResult,
            ChatContextCheckpoint,
            ChatViewState,
            SharedChatTable,
        ):
            await session.execute(delete(model).where(model.chat_id.in_(chat_ids)))
        result = await session.execute(delete(Chat).where(Chat.id.in_(chat_ids)))
        await session.commit()
        await emit_changes(recipients)
        return result.rowcount

    async def delete_chat_by_id(self, id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                return bool(await self._delete_chats(session, select(Chat.id).filter_by(id=id)))
        except HTTPException:
            raise
        except Exception:
            return False

    async def delete_chat_by_id_and_user_id(
        self, id: str, user_id: str, db: AsyncSession | None = None, *, children: list[str] | None = None
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                if children is not None:
                    tree = select(Chat.id).where(
                        Chat.user_id == user_id,
                        or_(
                            Chat.id == id,
                            and_(
                                Chat.meta['internal'].as_boolean().is_(True),
                                Chat.meta['parent_chat_id'].as_string() == id,
                            ),
                        ),
                    )
                    return bool(await self._delete_chats(session, tree, expected_ids={id, *children}))
                chat_ids = select(Chat.id).filter_by(id=id, user_id=user_id)
                return bool(await self._delete_chats(session, chat_ids))
        except HTTPException:
            raise
        except Exception:
            return False

    async def delete_container_chats(
        self,
        redis,
        actor_id: str,
        db: AsyncSession,
        *,
        note_ids: list[str],
        folder_ids: list[str] | None = None,
        owner_id: str | None = None,
    ):
        """Stop and delete the exact chat set before deleting its folders or notes."""
        from open_webui.runs import stop_item_runs

        internal = Chat.meta['internal'].as_boolean().is_(True)
        scope = and_(internal, Chat.meta['type'].as_string() == 'note', Chat.meta['note_id'].as_string().in_(note_ids))
        if folder_ids and owner_id:
            parents = select(Chat.id).where(Chat.user_id == owner_id, Chat.folder_id.in_(folder_ids))
            scope = or_(
                scope,
                and_(
                    Chat.user_id == owner_id,
                    or_(
                        Chat.folder_id.in_(folder_ids),
                        and_(internal, Chat.meta['parent_chat_id'].as_string().in_(parents)),
                    ),
                ),
            )
        expected = dict((await db.execute(select(Chat.id, Chat.user_id).where(scope))).all())
        for cid, author in expected.items():
            # Editing a shared note must not confer stop rights over another user's run.
            if author != actor_id:
                if await has_active_runs(redis, cid):
                    raise HTTPException(409, 'Another user has an active reply. Please try deleting again.')
            elif not (await stop_item_runs(redis, cid)).get('status'):
                raise HTTPException(409, 'Task cancellation has not finished. Please try deleting again.')
        await self._delete_chats(db, select(Chat.id).where(scope), expected_ids=set(expected))

    async def delete_chats_by_user_id(
        self, user_id: str, db: AsyncSession | None = None, *, expected_ids: set[str] | None = None
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await self._delete_chats(session, select(Chat.id).filter_by(user_id=user_id), expected_ids=expected_ids)
                return True
        except HTTPException:
            raise
        except Exception:
            return False

    async def delete_chats_by_user_id_and_folder_id(
        self, user_id: str, folder_id: str, db: AsyncSession | None = None
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                folder_chat_ids_stmt = select(Chat.id).filter_by(user_id=user_id, folder_id=folder_id)
                # Internal child chats sit outside the folder but go with their parent.
                chat_ids_stmt = select(Chat.id).where(
                    Chat.user_id == user_id,
                    or_(
                        Chat.folder_id == folder_id,
                        and_(
                            Chat.meta['internal'].as_boolean().is_(True),
                            Chat.meta['parent_chat_id'].as_string().in_(folder_chat_ids_stmt),
                        ),
                    ),
                )
                await self._delete_chats(session, chat_ids_stmt)
                return True
        except HTTPException:
            raise
        except Exception:
            return False

    async def move_chats_by_folder_id(
        self,
        folder_id: str,
        new_folder_id: str | None,
        db: AsyncSession | None = None,
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(folder_id=folder_id).values(folder_id=new_folder_id))
                await session.commit()

                return True
        except Exception:
            return False

    async def delete_shared_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        """Delete all shared chat snapshots created by a user."""
        from open_webui.models.shared_chats import SharedChat as SharedChatTable
        from open_webui.models.shared_chats import SharedChats

        try:
            async with get_async_db_context(db) as session:
                # Delete shared_chat rows for this user's chats
                await session.execute(delete(SharedChatTable).filter_by(user_id=user_id))

                # Clear share_id on all of this user's chats
                await session.execute(update(Chat).filter_by(user_id=user_id).values(share_id=None))
                await session.commit()

                return True
        except Exception:
            return False

    async def insert_chat_files(
        self,
        chat_id: str,
        message_id: str,
        file_ids: list[str],
        user_id: str,
        db: AsyncSession | None = None,
    ) -> list[ChatFileModel] | None:
        if not file_ids:
            return None

        async with get_async_db_context(db) as session:
            result = await session.execute(select(ChatFile.file_id).filter_by(chat_id=chat_id))
            chat_file_ids = set(result.scalars().all())
        # Remove duplicates and existing file_ids
        file_ids = list({file_id for file_id in file_ids if file_id and file_id not in chat_file_ids})
        if not file_ids:
            return None

        # Only link files the caller can read; blocks forging a chat_file row to another user's file.
        from open_webui.models.files import Files
        from open_webui.models.users import Users
        from open_webui.utils.access_control.files import has_access_to_file

        user = await Users.get_user_by_id(user_id, db=db)
        file_owner_ids = await Files.get_owner_ids_by_file_ids(file_ids, db=db)
        accessible_file_ids = []
        for file_id in file_ids:
            if file_id not in file_owner_ids:
                continue
            if (
                file_owner_ids[file_id] == user_id
                or (user and user.role == 'admin')
                or (user and await has_access_to_file(file_id, 'read', user, db=db))
            ):
                accessible_file_ids.append(file_id)
        file_ids = accessible_file_ids
        if not file_ids:
            return None

        try:
            async with get_async_db_context(db) as session:
                now = int(time.time())

                chat_files = [
                    ChatFileModel(
                        id=str(uuid.uuid4()),
                        user_id=user_id,
                        chat_id=chat_id,
                        message_id=message_id,
                        file_id=file_id,
                        created_at=now,
                        updated_at=now,
                    )
                    for file_id in file_ids
                ]

                results = [ChatFile(**chat_file.model_dump()) for chat_file in chat_files]

                session.add_all(results)
                await session.commit()

                return chat_files
        except Exception:
            return None

    async def get_chat_files_by_chat_id_and_message_id(
        self, chat_id: str, message_id: str, db: AsyncSession | None = None
    ) -> list[ChatFileModel]:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(ChatFile).filter_by(chat_id=chat_id, message_id=message_id).order_by(ChatFile.created_at.asc())
            )
            all_chat_files = result.scalars().all()
            return [ChatFileModel.model_validate(chat_file) for chat_file in all_chat_files]

    async def delete_chat_file(self, chat_id: str, file_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(delete(ChatFile).filter_by(chat_id=chat_id, file_id=file_id))
                await session.commit()
                return True
        except Exception:
            return False

    async def get_shared_chat_ids_by_file_id(
        self, file_id: str, owner_id: str, db: AsyncSession | None = None
    ) -> list[str]:
        """Return shared chats where the file owner owns the chat or attached the file."""
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.id)
                .join(ChatFile, Chat.id == ChatFile.chat_id)
                .filter(
                    ChatFile.file_id == file_id,
                    or_(Chat.share_id.isnot(None), Chat.folder_id.isnot(None)),
                    or_(Chat.user_id == owner_id, ChatFile.user_id == owner_id),
                )
            )
            return [row[0] for row in result.all()]

    async def update_chat_todos_by_id(self, id: str, todos: list[dict]) -> ChatModel | None:
        """Update the to-do list on a chat."""
        try:
            async with get_async_db_context() as session:
                chat = await session.get(Chat, id)
                if chat is None:
                    return None
                chat.todos = todos
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def get_chat_todos_by_id(self, id: str) -> list[dict]:
        """Read the to-do list from a chat (lightweight column query)."""
        async with get_async_db_context() as session:
            result = await session.execute(select(Chat.todos).filter_by(id=id))
            row = result.first()
            if row is None or row[0] is None:
                return []
            return row[0]


Chats = ChatTable()  # singleton chats repository
