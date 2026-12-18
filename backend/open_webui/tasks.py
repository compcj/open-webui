# tasks.py
import asyncio
import copy
import logging
from contextlib import suppress
from itertools import groupby
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisClusterException, RedisError

from open_webui.env import REDIS_KEY_PREFIX, REDIS_RESPONSE_STREAM_TTL, REDIS_TASK_TTL
from open_webui.utils.json_codec import JSONCodec, dumps_bytes
from open_webui.utils.misc import get_output_text
from open_webui.utils.response import get_response_delta_key, handle_responses_streaming_event

log = logging.getLogger(__name__)

# A dictionary to keep track of active tasks
tasks: dict[str, asyncio.Task] = {}
item_tasks = {}
response_streams: dict[str, dict] = {}


REDIS_TASKS_KEY = f'{REDIS_KEY_PREFIX}:tasks'
REDIS_ITEM_TASKS_KEY = f'{REDIS_KEY_PREFIX}:tasks:item'
REDIS_RESPONSE_STREAMS_KEY = f'{REDIS_KEY_PREFIX}:tasks:response_streams'
REDIS_TASK_STOP_KEY = f'{REDIS_KEY_PREFIX}:tasks:stop'
REDIS_PUBSUB_CHANNEL = f'{REDIS_KEY_PREFIX}:tasks:commands'
REDIS_PUBSUB_RECONNECT_INTERVAL = 1.0
REDIS_PUBSUB_MAX_RECONNECT_INTERVAL = 30.0
REDIS_TASK_STOP_POLL_INTERVAL = 0.5
TASK_STOP_TIMEOUT = 5.0
REDIS_TASK_STOP_TTL = max(REDIS_TASK_TTL, 300)


def cancel_local_task(task_id: str):
    task = tasks.get(task_id)
    # Repeated stop requests must not interrupt cancellation-state persistence
    # or transport cleanup that is already running in the owning task.
    if task and not task.done() and not task.cancelling() and not getattr(task, '_agent_cleanup_running', False):
        task.cancel()
    return task


async def redis_task_command_listener(app):
    redis: Redis = app.state.redis
    reconnect_interval = REDIS_PUBSUB_RECONNECT_INTERVAL

    while True:
        pubsub = None
        try:
            # RedisCluster can't route a pubsub subscribe until initialize() fills its slot cache.
            await redis.initialize()

            pubsub = redis.pubsub()
            await pubsub.subscribe(REDIS_PUBSUB_CHANNEL)
            reconnect_interval = REDIS_PUBSUB_RECONNECT_INTERVAL

            async for message in pubsub.listen():
                if message['type'] != 'message':
                    continue
                try:
                    command = JSONCodec.loads(message['data'])
                    if command.get('action') != 'stop':
                        continue

                    cancel_local_task(command.get('run_id') or command.get('task_id'))
                except Exception as e:
                    log.exception(f'Error handling distributed task command: {e}')
            log.warning('Redis task command listener stopped. Retrying.')
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception(f'Redis task command listener failed. Retrying: {e}')
        finally:
            if pubsub:
                with suppress(Exception):
                    await pubsub.aclose()

        await asyncio.sleep(reconnect_interval)
        reconnect_interval = min(reconnect_interval * 2, REDIS_PUBSUB_MAX_RECONNECT_INTERVAL)


async def redis_task_heartbeat(app):
    redis: Redis = app.state.redis
    next_heartbeat = asyncio.get_running_loop().time() + REDIS_TASK_TTL / 4
    while True:
        await asyncio.sleep(REDIS_TASK_STOP_POLL_INTERVAL)
        try:
            task_ids = list(tasks)
            if not task_ids:
                continue
            # Pub/Sub is only a fast notification. Stop requests survive a
            # subscriber disconnect independently of the task's liveness lease.
            pipe = redis.pipeline(transaction=False)
            for task_id in task_ids:
                pipe.get(f'{REDIS_TASK_STOP_KEY}:{task_id}')
            for task_id, state in zip(task_ids, await pipe.execute()):
                if state in ('cancelled', b'cancelled'):
                    cancel_local_task(task_id)

            now = asyncio.get_running_loop().time()
            if REDIS_TASK_TTL > 0 and now >= next_heartbeat:
                pipe = redis.pipeline(transaction=False)
                for task_id in task_ids:
                    # EXPIRE cannot recreate a task already removed by cleanup.
                    pipe.expire(f'{REDIS_TASKS_KEY}:{task_id}', REDIS_TASK_TTL)
                await pipe.execute()
                next_heartbeat = now + REDIS_TASK_TTL / 4
        except Exception:
            log.exception('Redis task heartbeat failed')


# Redis-enabled handlers


async def redis_save_task(redis: Redis, task_id: str, item_id: str | None):
    pipe = redis.pipeline(transaction=False)
    pipe.set(f'{REDIS_TASKS_KEY}:{task_id}', '1', ex=REDIS_TASK_TTL or None)
    pipe.hset(REDIS_TASKS_KEY, task_id, item_id or '')
    if item_id:
        pipe.sadd(f'{REDIS_ITEM_TASKS_KEY}:{item_id}', task_id)
    await pipe.execute()


async def redis_cleanup_task(redis: Redis, task_id: str, item_id: str | None):
    pipe = redis.pipeline(transaction=False)
    pipe.delete(f'{REDIS_TASKS_KEY}:{task_id}')
    pipe.hdel(REDIS_TASKS_KEY, task_id)
    pipe.hdel(REDIS_RESPONSE_STREAMS_KEY, task_id)
    pipe.delete(f'{REDIS_RESPONSE_STREAMS_KEY}:{task_id}')
    if item_id:
        pipe.srem(f'{REDIS_ITEM_TASKS_KEY}:{item_id}', task_id)
    await pipe.execute()


async def redis_list_tasks(redis: Redis, item_id: str | None = None) -> list[str]:
    task_ids = list(
        await redis.smembers(f'{REDIS_ITEM_TASKS_KEY}:{item_id}')
        if item_id is not None
        else await redis.hkeys(REDIS_TASKS_KEY)
    )
    if not task_ids or REDIS_TASK_TTL == 0:
        return task_ids

    pipe = redis.pipeline(transaction=False)
    for task_id in task_ids:
        pipe.exists(f'{REDIS_TASKS_KEY}:{task_id}')

    active = []
    for task_id, exists in zip(task_ids, await pipe.execute()):
        if exists:
            active.append(task_id)
        else:
            task_item_id = item_id if item_id is not None else await redis.hget(REDIS_TASKS_KEY, task_id)
            await redis_cleanup_task(redis, task_id, task_item_id or None)
    return active


async def redis_send_command(redis: Redis, command: dict):
    command_json = dumps_bytes(command)
    # RedisCluster doesn't expose publish() directly, but the
    # PUBLISH command broadcasts across all cluster nodes server-side.
    if hasattr(redis, 'nodes_manager'):
        await redis.execute_command('PUBLISH', REDIS_PUBSUB_CHANNEL, command_json)
    else:
        await redis.publish(REDIS_PUBSUB_CHANNEL, command_json)


async def cleanup_task(redis, task_id: str, id=None):
    """
    Remove a completed or canceled task from the global `tasks` dictionary.
    """

    async def acknowledge():
        # Pruning a lease must never publish this executing worker's ACK.
        await redis_cleanup_task(redis, task_id, id)
        await redis.set(f'{REDIS_TASK_STOP_KEY}:{task_id}', 'done', ex=REDIS_TASK_STOP_TTL)

    try:
        if redis:
            await acknowledge()
        return
    except (RedisClusterException, RedisError):
        log.warning('Redis task cleanup failed; retrying worker acknowledgement')
    finally:
        # Normal shutdown can drain the registry after the ACK. On failure
        # release the completed task and response before waiting on Redis.
        tasks.pop(task_id, None)  # Remove the task if it exists
        response_streams.pop(task_id, None)

        # If an ID is provided, remove the task from the item_tasks dictionary
        if id and task_id in item_tasks.get(id, []):
            item_tasks[id].remove(task_id)
            if not item_tasks[id]:  # If no tasks left for this ID, remove the entry
                item_tasks.pop(id, None)

    delay = REDIS_TASK_STOP_POLL_INTERVAL
    while True:
        await asyncio.sleep(delay)
        try:
            await acknowledge()
            return
        except (RedisClusterException, RedisError):
            delay = min(delay * 2, REDIS_PUBSUB_MAX_RECONNECT_INTERVAL)


async def create_task(
    redis, coroutine, id=None, task_id=None, *, before_start=None, on_complete=None, on_worker_exit=None
):
    """Register and bind before scheduling. Only a scheduled worker can confirm its exit."""
    task_id = task_id or str(uuid4())
    registered = False
    try:
        if redis:
            await redis_save_task(redis, task_id, id)
            registered = True
        if before_start is not None:
            await before_start()
    except BaseException:
        coroutine.close()
        try:
            if registered:
                await redis_cleanup_task(redis, task_id, id)
        finally:
            if on_complete is not None:
                await on_complete()
        raise

    async def completed():
        try:
            if on_complete is not None:
                await on_complete()
        finally:
            try:
                await cleanup_task(redis, task_id, id)
            finally:
                if on_worker_exit is not None:
                    await on_worker_exit()

    task = asyncio.create_task(coroutine)
    task.add_done_callback(lambda _: asyncio.create_task(completed()))
    tasks[task_id] = task
    if id:
        item_tasks.setdefault(id, []).append(task_id)
    return task_id, task


async def list_tasks(redis):
    """
    List all currently active task IDs.
    """
    if redis:
        return await redis_list_tasks(redis)
    return list(tasks.keys())


async def list_task_ids_by_item_id(redis, id):
    """
    List all tasks associated with a specific ID.
    """
    if redis:
        return await redis_list_tasks(redis, id)
    return list(item_tasks.get(id, []))


async def save_response_stream(
    redis,
    task_id: str | None,
    chat_id: str | None,
    message_id: str | None,
    output: list,
    sequence: int | None = None,
) -> int:
    """Save a snapshot and return its byte size; zero means it needs to be retried."""
    if not task_id or not chat_id or not message_id:
        return 0

    data = {
        'chat_id': chat_id,
        'message_id': message_id,
        'output': output,
        **({'sequence': sequence} if sequence is not None else {}),
    }

    if redis:
        snapshot = dumps_bytes(data) + b'\n'
        try:
            await redis.set(
                f'{REDIS_RESPONSE_STREAMS_KEY}:{task_id}',
                snapshot,
                ex=REDIS_RESPONSE_STREAM_TTL if REDIS_RESPONSE_STREAM_TTL > 0 else None,
            )
        except (RedisClusterException, RedisError):
            return 0
        return len(snapshot)
    else:
        response_streams[task_id] = {
            **data,
            'output': copy.deepcopy(output),
        }
        return 1


async def append_response_stream(
    redis: Redis | None,
    task_id: str,
    events: list[dict] | tuple[dict, ...],
    size: int = 0,
) -> int:
    """Append only to the snapshot we last wrote, including after a Redis retry."""
    if redis:
        delta = b''.join(dumps_bytes(event) + b'\n' for event in events)
        try:
            appended = await redis.eval(
                "if redis.call('strlen', KEYS[1]) ~= tonumber(ARGV[1]) then return 0 end "
                "redis.call('append', KEYS[1], ARGV[2]) "
                "if tonumber(ARGV[3]) > 0 then redis.call('expire', KEYS[1], ARGV[3]) end return 1",
                1,
                f'{REDIS_RESPONSE_STREAMS_KEY}:{task_id}',
                size,
                delta,
                REDIS_RESPONSE_STREAM_TTL,
            )
        except (RedisClusterException, RedisError):
            return 0
        return size + len(delta) if appended else 0

    stream = response_streams.get(task_id)
    if not stream:
        return 0
    response_streams[task_id] = apply_response_stream_events(stream, [copy.deepcopy(event) for event in events])
    return 1


def apply_response_stream_events(snapshot: dict, events: list[dict]) -> dict:
    output = snapshot['output']
    sequence = snapshot.get('sequence')
    # Join adjacent text deltas before applying them, avoiding a full text copy per token.
    for delta_key, group in groupby(events, key=get_response_delta_key):
        items = list(group)
        for event in reversed(items):
            if type(event.get('sequence')) is int:
                sequence = event['sequence']
                break
        if delta_key:
            first, *rest = items
            items = [{**first, 'delta': first['delta'] + ''.join(event['delta'] for event in rest)}]
        for event in items:
            output, _ = handle_responses_streaming_event(event, output)
    result = {**snapshot, 'output': output}
    if type(sequence) is int:
        result['sequence'] = sequence
    return result


def load_response_stream(value: str | bytes) -> dict:
    lines = value.split(b'\n' if isinstance(value, bytes) else '\n')
    snapshot, *events = (JSONCodec.loads(line) for line in lines if line)
    return apply_response_stream_events(snapshot, events)


async def get_response_streams_by_chat_id(redis, chat_id: str) -> list[dict]:
    task_ids = await list_task_ids_by_item_id(redis, chat_id)
    if not task_ids:
        return []

    if redis:
        pipe = redis.pipeline(transaction=False)
        for task_id in task_ids:
            pipe.get(f'{REDIS_RESPONSE_STREAMS_KEY}:{task_id}')
        values = await pipe.execute()
        # Replies started on older instances still use the shared hash during an upgrade.
        if any(value is None for value in values):
            legacy = await redis.hmget(REDIS_RESPONSE_STREAMS_KEY, task_ids)
            values = [value if value is not None else old for value, old in zip(values, legacy)]
        streams = []
        for value in values:
            if not value:
                continue
            try:
                data = load_response_stream(value)
            except Exception:
                continue
            if data.get('chat_id') == chat_id:
                data['content'] = get_output_text(data['output'])
                streams.append(data)
        return streams

    return [
        {**stream, 'content': get_output_text(stream['output'])}
        for task_id in task_ids
        if (stream := response_streams.get(task_id)) and stream.get('chat_id') == chat_id
    ]


async def clear_response_stream(redis, task_id: str | None):
    if not task_id:
        return
    if redis:
        pipe = redis.pipeline(transaction=False)
        pipe.delete(f'{REDIS_RESPONSE_STREAMS_KEY}:{task_id}')
        pipe.hdel(REDIS_RESPONSE_STREAMS_KEY, task_id)
        await pipe.execute()
    else:
        response_streams.pop(task_id, None)


async def stop_task(redis, task_id: str, *, allow_missing=False):
    """Request cancellation and acknowledge it only after the owner finishes."""
    task = cancel_local_task(task_id)
    if task:
        # wait() neither cancels the task again on timeout nor propagates a
        # disconnect of the stop request into the task's cleanup.
        done, _ = await asyncio.wait({task}, timeout=TASK_STOP_TIMEOUT)
        if done:
            return {'status': True, 'message': f'Task {task_id} stopped.'}
    elif redis:
        stop_key = f'{REDIS_TASK_STOP_KEY}:{task_id}'
        if await redis.get(stop_key) in ('done', b'done'):
            return {'status': True, 'message': f'Task {task_id} already stopped.'}
        if (
            not allow_missing
            and await redis.hget(REDIS_TASKS_KEY, task_id) is None
            and await redis.get(stop_key) is None
        ):
            return {'status': False, 'message': f'Task with ID {task_id} not found.'}

        # NX cannot overwrite an acknowledgement racing this request. Keep the
        # intent separate from the lease so expiry pruning cannot erase it.
        await redis.set(stop_key, 'cancelled', nx=True, ex=REDIS_TASK_STOP_TTL)
        try:
            await redis_send_command(redis, {'action': 'stop', 'task_id': task_id})
        except Exception:
            log.exception('Could not publish task cancellation; the owner will poll the saved request')

        deadline = asyncio.get_running_loop().time() + TASK_STOP_TIMEOUT
        while True:
            if await redis.get(stop_key) in ('done', b'done'):
                return {'status': True, 'message': f'Task {task_id} stopped.'}
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(REDIS_TASK_STOP_POLL_INTERVAL, remaining))
    else:
        return {'status': False, 'message': f'Task with ID {task_id} not found.'}

    return {'status': False, 'message': 'Task cancellation has not finished. Please try stopping again.'}


async def stop_item_tasks(redis: Redis, item_id: str):
    """
    Stop all tasks associated with a specific item ID.
    """
    task_ids = await list_task_ids_by_item_id(redis, item_id)
    if not task_ids:
        return {'status': True, 'message': f'No tasks found for item {item_id}.'}

    results = await asyncio.gather(*(stop_task(redis, task_id) for task_id in task_ids))
    if failed := next((result for result in results if not result.get('status')), None):
        return failed

    return {'status': True, 'message': f'All tasks for item {item_id} stopped.'}


async def has_active_tasks(redis, chat_id: str) -> bool:
    """Check if a chat has any active tasks."""
    task_ids = await list_task_ids_by_item_id(redis, chat_id)
    return len(task_ids) > 0
