"""Measure V2 context retention with a synthetic inventory task.

Run from the repository root with PYTHONPATH=backend python backend/tests/v2_compaction_benchmark.py.
Real V2 planning, checkpoint replay and summary chunking run against an in-memory shared chat.
The synthetic summary provider copies recognizable evidence. A lossy control forgets one old
record on each rewrite. The task score measures whether a deterministic reader can still
produce the correct total with matching evidence. This does not measure LLM quality.
Tokens are local estimates for the simulated calls. Timings include local replay and planning,
and exclude a real database, tool execution, network, model inference and the fresh comparison.
"""

import asyncio
import json
import math
import re
import statistics
import time
from collections import Counter

import pytest

from open_webui.utils import context_compaction_v2 as v2
from open_webui.utils.context_compaction_dispatch import apply_context_compaction, run_with_context_retry
from open_webui.utils.openai_compatibility import fold_v2_context
from test_context_compaction_recovery import MemoryStore, engine, replay, tool_loop, tool_output

ROUNDS = 42
WINDOW = 4200
CONSTRAINT = 'Use units only. Keep the source and result ID for each item.'
ROW = re.compile(r'SKU-\d+ has \d+ units \[\d+\] = invoice-\d+ result_id=receipt-\d+')


def evidence(index):
    return (
        f'SKU-{index:03} has {100 + 7 * index} units',
        f'[{index}] = invoice-{index:03}',
        f'result_id=receipt-{index:03}',
    )


def total(text):
    return sum(int(value) for value in re.findall(r'SKU-\d+ has (\d+) units', text))


def score(text, records):
    facts, citations, result_ids = zip(*records)
    matched = sum(' '.join(record) in text for record in records)
    return {
        'facts': sum(fact in text for fact in facts),
        'citations': sum(citation in text for citation in citations),
        'result_ids': sum(identity in text for identity in result_ids),
        'matched_records': matched,
        'constraint_retained': CONSTRAINT in text,
        'total_units': total(text),
        'task_success_proxy': matched == len(records) and CONSTRAINT in text and total(text) == total(' '.join(facts)),
    }


async def summarize(messages, previous, settings, tokens, lossy):
    # One large summary window makes a single pass over all the originals possible.
    models = {'summary': {'info': {'meta': {'context_window': 128000}}}}

    def budget(fixed, scale):
        return v2.resolve_summary_budget(settings, 'summary', models, {}, fixed_tokens=fixed, output_scale=scale)

    async def provider(body):
        text = body['messages'][-1]['content']
        if lossy and previous:
            text = text.replace(previous, ROW.sub('', previous, count=1), 1)
        retained = [CONSTRAINT] if CONSTRAINT in text else []
        result = '\n'.join([*retained, *ROW.findall(text)])
        tokens['summary_calls'] += 1
        tokens['summary_input'] += v2.estimate_payload_tokens(body)
        tokens['summary_output'] += v2.estimate_text(result)
        return {'choices': [{'message': {'content': result}, 'finish_reason': 'stop'}]}

    return await v2.progressive_summary(
        messages, previous, settings, {'model': 'summary'}, 0, provider, budget_for=budget
    )


async def benchmark(*, lossy=False):
    # The constraint is in a completed turn. Copying the still-live question cannot recover it.
    messages = {
        'policy': {'id': 'policy', 'role': 'user', 'content': CONSTRAINT},
        'ack': {'id': 'ack', 'role': 'assistant', 'parentId': 'policy', 'content': 'Understood.'},
        **tool_loop(0),
    }
    messages['u0'].update(parentId='ack', content='Total the inventory from all invoices.')
    store = MemoryStore(messages, 'a0', shared=True)
    records, latency, missing = [], [], []
    tokens, fresh_tokens = Counter(), Counter()
    newest = 0
    encoder = v2.token_encoder()
    with pytest.MonkeyPatch.context() as mp:
        request, state, _, _ = engine(mp, store, 'u0', window=WINDOW, recent_tokens=1300)
        settings = state['settings']

        async def generate(_request, _user, _model, _models, selected, previous, settings, **kwargs):
            return await summarize(selected, previous, settings, tokens, lossy)

        mp.setattr(v2, 'generate_summary', generate)

        async def send():
            body = await apply_context_compaction(request, None, replay(store), {'message_id': 'a0'}, 'm')
            body = fold_v2_context(body, state)
            size = v2.estimate_payload_tokens(body)
            if size > state['last_usage']['input_budget']:
                raise AssertionError(f'Provider received {size} input tokens above budget')
            text = '\n'.join(v2.text_content(message) for message in body['messages'])
            answer = f'Total: {total(text)} units'
            tokens['chat_input'] += size
            tokens['chat_output'] += v2.estimate_text(answer)
            return {'context': text, 'usage': {'prompt_tokens': size}}

        for index in range(1, ROUNDS + 1):
            records.append(evidence(index))
            # Unimportant material fills the window. Only a verbatim tool reply contains the entire suffix.
            raw = ' '.join(records[-1]) + ' x' * 1000
            messages['a0']['output'].extend(tool_output(index, raw))
            started = time.perf_counter()
            reply = await run_with_context_retry(request, send)
            latency.append((time.perf_counter() - started) * 1000)
            context = reply['context']
            newest += raw in context
            if len(store.checkpoints) > len(missing):
                missing.append(index - score(context, records)['matched_records'])

        # Compare the final provider-visible context to one fresh summary of the very same raw branch.
        raw_branch = v2.branch_messages(messages, 'a0')
        originals = v2.saved_summary_messages(raw_branch, v2.source_refs(raw_branch))
        fresh = await summarize(originals, '', settings, fresh_tokens, lossy)

    final_score, fresh_score = score(context, records), score(fresh, records)
    return {
        'synthetic_summary': 'forget_one_per_rewrite' if lossy else 'copy_evidence',
        'tokenizer': encoder.name if encoder else 'utf8',
        'chat_window': WINDOW,
        'rounds': ROUNDS,
        'compactions': len(store.checkpoints),
        'newest_verbatim': newest,
        'missing_records_after_each_compaction': missing,
        'incremental': final_score,
        'fresh': fresh_score,
        'lost_vs_fresh': fresh_score['matched_records'] - final_score['matched_records'],
        'summary_calls': tokens.pop('summary_calls', 0),
        'estimated_tokens': {**tokens, 'total': tokens.total()},
        'fresh_comparison_only': fresh_tokens,
        'local_round_ms': {
            'median': round(statistics.median(latency), 3),
            'p95': round(sorted(latency)[math.ceil(0.95 * len(latency)) - 1], 3),
        },
    }


async def main():
    print(json.dumps([await benchmark(lossy=lossy) for lossy in (False, True)], indent=2))


if __name__ == '__main__':
    asyncio.run(main())
