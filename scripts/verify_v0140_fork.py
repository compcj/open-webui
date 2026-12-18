"""Companion checks for open-webui/tests c8979811. Run in its isolated integration harness.

The original upstream tests must also run unmodified. See docs/upstream/v0.14.0-review.md.
"""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from harness import upstream as provider
from harness.chat import ask, send_message, wait_for_reply
from harness.chat_history import seed_chat
from integration.chat import test_approval_resume_history as approval
from integration.chat.test_approval_resume_history import chat_settings
from integration.models import test_router_model_override as router
from integration.models.test_router_model_override import routed_model, router_model
from unit.footprint import test_process_state_inventory as footprint

pytestmark = [pytest.mark.requires_source, pytest.mark.regression]
RULES = '### Tool sources and citations'


def test_documented_process_state_delta():
    root = Path(os.environ['OPEN_WEBUI_SOURCE_DIR']) / 'open_webui'
    found = footprint._find_process_state(root)
    # Freeze the *difference* from the pinned inventory. Lifetime and retries
    # are tested by the socket, temporary runtime and worker suites.
    assert {key: found[key] for key in found.keys() - footprint.KNOWN.keys()} == {
        'INTERACTION_AUTH_PENDING': 'socket/main.py',
        '_pending_completions': 'utils/temporary_context_runtime.py',
        'tasks': 'tasks.py',
        'item_tasks': 'tasks.py',
    }


@pytest.mark.parametrize('mode', ['off', 'legacy'])
def test_frozen_prefix_and_single_approval_history(mode, chat_settings, make_user, upstream):
    compact = mode == 'legacy'
    chat_settings(
        ENABLE_TOOL_PERMISSIONS=True,
        CONTEXT_COMPACTION_MODE=mode,
        ENABLE_CONTEXT_COMPACTION=compact,
        CONTEXT_COMPACTION_TOKEN_THRESHOLD=50,
        CONTEXT_COMPACTION_TOKEN_CAP=50,
        CONTEXT_COMPACTION_RETENTION_PERCENTAGE=50,
    )
    prompt = 'Read the current time.'
    if compact:
        for _ in range(2):
            upstream.queue(provider.text(approval.SUMMARY, match=approval.is_summary_request))
    else:
        upstream.queue(provider.text('Earlier reply', match=provider.answering('Earlier question')))
    upstream.queue(
        provider.tool_call('get_current_timestamp', {}, match=provider.answering(prompt)),
        provider.text('Time recorded.', match=provider.answering(prompt)),
    )
    with make_user().client() as client:
        if compact:
            chat_id, parent = seed_chat(client, approval.turns(4))
        else:
            first, _ = ask(client, 'Earlier question')
            chat_id, parent = first.chat_id, first.assistant_message_id
        turn = send_message(
            client,
            prompt,
            chat_id=chat_id,
            parent_id=parent,
            params={'tool_approval_mode': 'ask'},
            history=[{'role': 'system', 'content': 'Keep answers short.'}] if compact else [],
        )
        approval.approve_the_pending_call(client, turn)
        messages = approval.follow_up_after_approval(upstream)
        assert wait_for_reply(client, turn)['content'].endswith('Time recorded.')

    assert approval.roles(messages) == ['system', 'user', 'assistant', 'user', 'assistant', 'tool']
    prefix, question, answer, current, call, result = messages
    assert prefix['content'].count(RULES) == 1
    assert prefix['content'].count(approval.SUMMARY) == int(compact)
    if compact:
        assert question['content'].startswith('question 4 ')
        assert answer['content'].startswith('answer 4 ')
    else:
        assert (question['content'], answer['content']) == ('Earlier question', 'Earlier reply')
    assert current['content'] == prompt
    assert [tool['id'] for tool in call['tool_calls']] == [result['tool_call_id']] == ['call_1']


def test_router_target_and_frozen_prefix(admin, make_user, upstream, routed_model, router_model):
    router._edit_in_settings_models(admin, router_model)
    upstream.reset()
    with make_user().client() as client:
        assert router._listed(client, router_model)
        for _ in range(6):
            prompt = str(uuid4())
            matches = provider.answering(prompt)
            upstream.queue(provider.text('routed', match=matches))
            _, answer = ask(client, prompt, model=router_model)
            assert answer['selectedModelId'] == routed_model
            (request,) = [body for body in upstream.chat_requests() if matches(body)]
            (system,) = [m['content'] for m in request['messages'] if m['role'] == 'system']
            assert system.startswith(router.ROUTE_SYSTEM_PROMPT + '\n' + RULES)
            assert system.count(router.ROUTE_SYSTEM_PROMPT) == system.count(RULES) == 1
