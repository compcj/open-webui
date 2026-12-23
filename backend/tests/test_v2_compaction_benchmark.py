"""Quality checks independent of machine speed and provider availability."""

import pytest

from v2_compaction_benchmark import CONSTRAINT, ROUNDS, benchmark, evidence, score


@pytest.mark.asyncio
@pytest.mark.parametrize('lossy', [False, True])
async def test_shared_history_across_repeated_compaction(lossy):
    report = await benchmark(lossy=lossy)
    compactions = report['compactions']
    assert compactions >= 10
    assert report['newest_verbatim'] == ROUNDS
    assert report['summary_calls'] == compactions
    assert report['fresh_comparison_only']['summary_calls'] == 1
    assert report['fresh']['task_success_proxy']
    assert report['fresh']['total_units'] == 10521

    expected_losses = list(range(compactions)) if lossy else [0] * compactions
    assert report['missing_records_after_each_compaction'] == expected_losses
    assert report['lost_vs_fresh'] == expected_losses[-1]
    final = report['incremental']
    assert final['facts'] == final['citations'] == final['result_ids'] == ROUNDS - expected_losses[-1]
    assert final['constraint_retained']
    assert final['task_success_proxy'] == (not lossy)
    counts = report['estimated_tokens']
    assert all(counts[key] > 0 for key in ('chat_input', 'chat_output', 'summary_input', 'summary_output'))
    assert counts['total'] == sum(counts[key] for key in counts if key != 'total')


def test_reader_requires_matched_evidence_and_avoids_double_counting():
    first, second = evidence(1), evidence(2)
    records = [first, second]
    valid = '\n'.join([CONSTRAINT, ' '.join(first), ' '.join(second)])
    assert score(valid, records)['task_success_proxy']
    swapped = valid.replace(first[2], 'placeholder').replace(second[2], first[2]).replace('placeholder', second[2])
    assert score(swapped, records)['result_ids'] == 2
    assert not score(swapped, records)['task_success_proxy']
    assert not score(valid.replace(CONSTRAINT, ''), records)['task_success_proxy']
    assert not score(valid + '\n' + ' '.join(first), records)['task_success_proxy']
