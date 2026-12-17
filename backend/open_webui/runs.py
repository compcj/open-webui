"""0.14 public names share the worker registry and stop ledger with legacy callers."""

from open_webui import tasks as _worker
from open_webui.tasks import (
    REDIS_PUBSUB_MAX_RECONNECT_INTERVAL as REDIS_PUBSUB_MAX_RECONNECT_INTERVAL,
    REDIS_PUBSUB_RECONNECT_INTERVAL as REDIS_PUBSUB_RECONNECT_INTERVAL,
    REDIS_TASKS_KEY as REDIS_RUNS_KEY,
    REDIS_PUBSUB_CHANNEL as REDIS_PUBSUB_CHANNEL,
    REDIS_ITEM_TASKS_KEY as REDIS_ITEM_RUNS_KEY,
    REDIS_RESPONSE_STREAMS_KEY as REDIS_RESPONSE_STREAMS_KEY,
    tasks as runs,
    cleanup_task as cleanup_run,
    item_tasks as item_runs,
    response_streams as response_streams,
    redis_task_command_listener as redis_run_command_listener,
    redis_task_heartbeat as redis_run_heartbeat,
    redis_list_tasks as redis_list_runs,
    list_tasks as list_runs,
    list_task_ids_by_item_id as list_run_ids_by_item_id,
    get_response_streams_by_chat_id as get_response_streams_by_chat_id,
    apply_response_stream_events as apply_response_stream_events,
    load_response_stream as load_response_stream,
    stop_item_tasks as stop_item_runs,
    has_active_tasks as has_active_runs,
)


async def create_run(redis, coroutine, id=None, run_id=None, **hooks):
    return await _worker.create_task(redis, coroutine, id=id, task_id=run_id, **hooks)


async def stop_run(redis, run_id, *, allow_missing=False):
    return await _worker.stop_task(redis, run_id, allow_missing=allow_missing)


async def save_response_stream(redis, run_id, chat_id, message_id, output, sequence=None):
    return await _worker.save_response_stream(redis, run_id, chat_id, message_id, output, sequence)


async def append_response_stream(redis, run_id, *args, **kwargs):
    return await _worker.append_response_stream(redis, run_id, *args, **kwargs)


async def clear_response_stream(redis, run_id):
    return await _worker.clear_response_stream(redis, run_id)
