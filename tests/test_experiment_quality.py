"""Quality guard on `experiment report`: outcomes joined over the same before/after windows gate the verdict."""

import json

import pytest

from tokenscope import experiment as ex, outcomes
from test_experiment import EXP, T, DAY, build, sessions


def rows_with_ids(rows):
    for i, r in enumerate(rows):
        r['event_id'] = f'e{i}'
    return rows


def tasks(prefix, n, passed):
    """One outcome per session prefix0..prefix{n-1}; the first `passed` pass."""
    return [outcomes._task(f'{prefix}-t{i}', i < passed, sid=f'{prefix}{i}') for i in range(n)]


def rep(rows, ts, **kw):
    return ex.report(EXP, rows, {}, {}, '.', now=T + 12 * DAY, tasks=ts, **kw)


S = T + 10 * DAY  # EXP['started_at']
CHEAPER = ((1000, 0, 1000), (1000, 800, 0))


def test_held_keeps_improved_and_reports_cost_per_success():
    r = rep(rows_with_ids(build(*CHEAPER)), tasks('b', 30, 27) + tasks('a', 30, 30))
    q = r['quality']
    assert q['status'] == 'held' and r['verdict'] == 'improved' and r['vs_same_length']['verdict'] == 'improved'
    assert (q['before']['outcomes'], q['before']['passed'], q['after']['passed']) == (30, 27, 30)
    # before: 2 calls x 1250 wu per session-task, 27 successes; after: 2 x 280, 30 successes
    assert q['before']['weighted_per_success'] == round(30 * 2500 / 27, 2) and q['after']['weighted_per_success'] == 560
    assert q['diff'] == 0.1 and q['interval'][0] >= -ex.QUALITY_MARGIN
    assert any(s.startswith('keep the change') for s in r['next'])


def test_regression_rejects_a_cost_improvement():
    r = rep(rows_with_ids(build(*CHEAPER)), tasks('b', 30, 30) + tasks('a', 30, 15))
    assert r['quality']['status'] == 'regressed' and r['quality']['interval'][1] < 0
    assert r['verdict'] == 'rejected (quality regressed)' and any(s.startswith('revert the change') for s in r['next'])


def test_regression_is_surfaced_without_a_cost_change():
    same = ((1000, 0, 1000), (1000, 0, 1000))
    r = rep(rows_with_ids(build(*same)), tasks('b', 30, 30) + tasks('a', 30, 15))
    assert r['verdict'] == 'no detectable change (quality regressed)'


def test_small_samples_are_unclear_not_held():
    r = rep(rows_with_ids(build(*CHEAPER)), tasks('b', 10, 10) + tasks('a', 10, 9))
    assert r['quality']['status'] == 'unclear' and r['verdict'] == 'improved (quality unclear)'
    assert any(s.startswith('record more outcomes') for s in r['next'])


def test_too_few_outcomes_not_checked_with_counts():
    r = rep(rows_with_ids(build(*CHEAPER)), tasks('b', 5, 5) + tasks('a', 30, 30))
    q = r['quality']
    assert q['status'] == 'not checked' and '5 before / 30 after' in q['reason'] and q['diff'] is None
    assert r['verdict'] == 'improved (quality not checked)'
    assert any('tokenscope outcome run' in s for s in r['next'])


def test_no_outcomes_and_unreadable_reason():
    rows = rows_with_ids(build(*CHEAPER))
    assert rep(rows, None)['quality']['reason'] == 'no outcomes recorded'
    assert rep(rows, None, outcomes_reason='outcomes unreadable: x')['quality']['reason'] == 'outcomes unreadable: x'


def test_tasks_outside_the_profile_or_unjoined_are_skipped_and_counted():
    extra = [outcomes._task('ctl', True, sid='cb0'), outcomes._task('ghost', True, sid='nope'),
             outcomes._task('old', True, start=S - 5 * DAY, end=S - 5 * DAY + 10)]
    rows = rows_with_ids(build(*CHEAPER))
    rows += rows_with_ids(sessions('p', 1, S - 5 * DAY, (1000, 0, 0), 'old'))  # before the before window
    for i, r in enumerate(rows):
        r['event_id'] = f'x{i}'
    q = rep(rows, tasks('b', 30, 30) + tasks('a', 30, 30) + extra)['quality']
    assert q['skipped'] == {'other profiles only': 1, 'not joined to the ledger': 1, 'outside both windows': 1}
    assert q['before']['outcomes'] == q['after']['outcomes'] == 30


def test_newcombe_matches_published_example(monkeypatch):
    # Newcombe (1998) method 10, 56/70 vs 48/80 at 95%: 0.0524 .. 0.3339
    monkeypatch.setattr(ex, 'Z90', 1.959964)
    d, lo, hi = ex.pass_rate_diff(48, 80, 56, 70)
    assert round(d, 4) == 0.2 and round(lo, 4) == 0.0524 and round(hi, 4) == 0.3339


@pytest.mark.parametrize('verdict,status,want', [
    ('improved', 'held', 'improved'),
    ('improved (control not checked)', 'unclear', 'improved (control not checked; quality unclear)'),
    ('inconclusive (model mix shifted)', 'not checked', 'inconclusive (model mix shifted)'),
    ('worse', 'regressed', 'worse (quality regressed)'),
    ('improved (control not checked)', 'regressed', 'rejected (quality regressed)'),
])
def test_gated(verdict, status, want):
    assert ex.gated(verdict, dict(status=status)) == want


def test_load_outcomes(tmp_path):
    assert ex.load_outcomes(tmp_path) == (None, 'no outcomes recorded')
    good = tmp_path / 'r.jsonl'
    good.write_text(json.dumps(dict(id='t1', passed=True, session_id='s')) + '\n')
    ts, why = ex.load_outcomes(tmp_path, [good])
    assert why is None and [t['id'] for t in ts] == ['t1']
    bad = tmp_path / 'bad.jsonl'
    bad.write_text('{nope\n')
    ts, why = ex.load_outcomes(tmp_path, [bad])
    assert ts is None and why.startswith('outcomes unreadable')


def test_empty_before_window_says_restart_not_wait():
    r = rep(rows_with_ids(build(*CHEAPER, n_before=0)), None)
    assert r['vs_same_length']['sessions'][0] == 0 and any(s.startswith('no ledger data before the start') for s in r['next'])
    assert not any(s.startswith('keep it running') for s in r['next'])
    thin = rep(rows_with_ids(build(*CHEAPER, n_before=3)), None)
    assert any(s.startswith('keep it running: 3 sessions before') for s in thin['next'])


def test_outcomes_sharing_calls_withhold_the_guard():
    ts = tasks('b', 30, 30) + tasks('a', 30, 30) + [outcomes._task('dup', True, sid='a0')]  # second outcome on session a0
    q = rep(rows_with_ids(build(*CHEAPER)), ts)['quality']
    assert q['status'] == 'not checked' and q['shared_calls'] == 2 and 'not independent' in q['reason']


def test_task_spanning_the_start_is_skipped_so_cost_never_crosses():
    rows = rows_with_ids(build(*CHEAPER))
    rows.append(dict(rows[0], session_id='b0', started_at=S + 100, ended_at=S + 101, event_id='late'))  # b0 runs past the start
    q = rep(rows, tasks('b', 30, 30) + tasks('a', 30, 30))['quality']
    assert q['skipped'] == {'spans a window edge': 1} and q['before']['outcomes'] == 29


def test_unknown_usage_affected_call_still_makes_the_task_eligible():
    rows = rows_with_ids(build(*CHEAPER))
    for r in rows:  # session b0 runs on the control profile (known usage) plus one affected call with unknown usage
        if r['session_id'] == 'b0':
            r['profile'] = 'c'
    rows.append(dict(rows[0], profile='p', session_id='b0', input_tokens=None, output_tokens=None, event_id='unk',
                     started_at=rows[0]['started_at'] + 5))
    q = rep(rows, tasks('b', 30, 30) + tasks('a', 30, 30))['quality']
    assert 'other profiles only' not in q['skipped'] and q['before']['outcomes'] == 30 and q['before']['partially_unknown'] == 1
    assert 'unknown usage: a lower bound' in ex.render(rep(rows, tasks('b', 30, 30) + tasks('a', 30, 30)))


def test_all_fail_is_not_held_and_never_says_keep():
    r = rep(rows_with_ids(build(*CHEAPER)), tasks('b', 30, 0) + tasks('a', 30, 0))
    assert r['quality']['status'] == 'not checked' and r['quality']['reason'] == 'no verified successes on either side'
    assert r['verdict'] == 'improved (quality not checked)' and not any(s.startswith('keep the change') for s in r['next'])


def test_unreadable_outcomes_reason_has_no_path_or_ids(tmp_path):
    bad = tmp_path / 'secret-dir' / 'r.jsonl'
    bad.parent.mkdir()
    bad.write_text(json.dumps(dict(id='secret-id', passed=True)) + '\n' + json.dumps(dict(id='secret-id', passed=False)) + '\n')
    ts, why = ex.load_outcomes(tmp_path, [bad])
    assert ts is None and 'secret' not in why and why.startswith('outcomes unreadable (InputError)')


def test_all_unknown_usage_task_counts_for_pass_rate_not_cost():
    rows = rows_with_ids(build(*CHEAPER))
    for r in rows:
        if r['session_id'] == 'a0':
            r['input_tokens'] = r['output_tokens'] = None
    r = rep(rows, tasks('b', 30, 30) + [outcomes._task('a-t0', False, sid='a0')] + tasks('a', 30, 30)[1:])
    a = r['quality']['after']
    assert (a['outcomes'], a['passed'], a['cost_unknown']) == (30, 29, 1) and 'not joined to the ledger' not in r['quality']['skipped']
    assert 'no usage reported count for pass rate only' in ex.render(r)


def test_time_window_tasks_join_by_affected_profile_window():
    rows = rows_with_ids(build(*CHEAPER))
    first = {}
    for r in rows:
        first.setdefault(r['session_id'], r['started_at'])
    ts = [outcomes._task(f'w{sid}', True, start=t0 - 1, end=t0 + 1) for sid, t0 in sorted(first.items()) if sid[0] in 'ab']
    q = rep(rows, ts)['quality']
    assert q['before']['outcomes'] == q['after']['outcomes'] == 30 and not q['skipped']


def test_margin_rows_do_not_change_cost_verdict():
    rows = rows_with_ids(build(*CHEAPER))
    early = rows_with_ids(sessions('p', 3, S - 15 * DAY, (1000, 0, 0), 'early'))  # before the 14d baseline, inside the 2-day margin
    for i, r in enumerate(early):
        r['event_id'] = f'm{i}'
    plain, extra = rep(rows, None), rep(rows + early, None)
    for k in ('vs_same_length', 'vs_14d_baseline', 'before', 'after', 'baseline_14d'):
        assert plain[k] == extra[k], k


def test_render_shows_verdict_quality_and_next():
    text = ex.render(rep(rows_with_ids(build(*CHEAPER)), tasks('b', 30, 27) + tasks('a', 30, 30)))
    lines = text.splitlines()
    assert lines[1] == 'VERDICT: improved' and lines[2].startswith('cost vs same-length before: improved')
    assert 'quality: held' in text and 'before: 27/30 passed (90.0%)' in text and 'NEXT: keep the change' in text
