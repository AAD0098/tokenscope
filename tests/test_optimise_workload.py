"""R16 workload-normalised efficiency and verification plans (docs/recommendations.md).

Expected results, written before the engine was run. A stratum = project x profile x model x kind x explicit labels;
R16 compares the earlier half of a stratum's tasks (by first ledger call) with its later half, needs 30 joined outcomes in
each half (outcomes.MIN_RELIABLE_N) and never compares across strata or reads prompt text.

F1 two strata of different difficulty (alpha/easy ~10K tokens per task, beta/hard ~100K), each flat, 80 tasks each:
   no R16 finding at all (the pooled gap is difficulty, not drift); nothing emitted to collect either (both compared).
F2 one stratum, 40 tasks at ~10K then 40 at ~30K, all pass: exactly one R16 finding, direction 'higher', status
   'experiment', evidence 'inferred', category 'workload', scope project alpha / profile coder / model m, n 40 and 40.
F3 same shape with 20 + 20 tasks: no drift finding (the difference may be real, n is below the minimum); one
   evidence_collection finding, insufficient_evidence, saying '20 of 30 joined outcomes in the earlier period, 20 of 30 in the later'.
F4 only 10 tasks: evidence_collection naming '5 of 30 joined outcomes in the earlier period'; no performance claim.
F5 F2 plus 15 tasks whose calls have unknown usage and 3 tasks with one unknown call of two: still one finding;
   excluded.unknown_usage == 15 and partially_unknown_usage == 3; they never count as zero cost (the interval is unchanged).
F6 mixed profiles: a coder stratum (F2 shape), a research stratum (40 tasks, 50x the cost, flat) and 12 tasks whose calls
   are split 50/50 between the two profiles: the finding is for coder only; research is never compared with coder
   (no finding names it, research is a separate stratum below the minimum or flat); excluded.mixed_profile_or_model == 12.
F7 tasks with no recorded project (session absent from state.db): excluded.no_project == their count; if that leaves
   no stratum the result is an evidence_collection finding.
F8 explicit labels split a stratum: the same 80 tasks with difficulty=easy for the cheap half and difficulty=hard for the
   expensive half are two strata (40 each, each flat): no finding.
"""

import json
import re
import shlex

import pytest

from tokenscope import cli, outcomes
from tokenscope import optimise as op
from tests.test_optimise import NOW, T0, doc_of, errors, row, snap, SCHEMA


def stratum(name, n, prompts, passed=lambda i: True, project='alpha', profile='coder', model='m', labels=None, known=True,
            start=T0, with_meta=True):
    """rows, meta, tasks for n one-call tasks; prompts(i) is the call's input tokens."""
    rows, meta, tasks = [], {}, []
    for i in range(n):
        sid = f'{name}{i}'
        rows.append(dict(row(sid, 0, start + i * 60, prompts(i), profile=profile, model=model, known=known), prompt='SECRET-PROMPT-TEXT'))
        if with_meta:
            meta[sid] = dict(model=model, cwd=None, root=f'/repos/{project}', parent=None)
        tasks.append(outcomes._task(f't-{sid}', passed(i), sid=sid, labels=labels))
    return rows, meta, tasks


def combine(*parts):
    rows, meta, tasks = [], {}, []
    for r, m, t in parts:
        rows += r
        meta.update(m)
        tasks += t
    return snap(rows=rows, meta=meta, tasks=tasks)


def drift(name='a', n1=40, n2=40, **kw):
    cheap = stratum(name + 'x', n1, lambda i: 10_000 + (i % 5) * 100, **kw)
    dear = stratum(name + 'y', n2, lambda i: 30_000 + (i % 5) * 100, start=T0 + 10_000, **kw)
    return [(cheap[0] + dear[0], {**cheap[1], **dear[1]}, cheap[2] + dear[2])]


def r16(s):
    return op.r16_workload(s)


def test_f1_different_difficulty_strata_are_never_compared():
    s = combine(stratum('e', 80, lambda i: 10_000 + (i % 5) * 100, project='alpha', labels={'difficulty': 'easy'}),
                stratum('h', 80, lambda i: 100_000 + (i % 5) * 1_000, project='beta', labels={'difficulty': 'hard'}))
    assert r16(s) == []


def test_f2_same_stratum_difference_is_a_finding_with_n_in_evidence():
    s = combine(*drift())
    (f,) = r16(s)
    o = f['observation']
    assert f['category'] == 'workload' and f['status'] == 'experiment' and f['evidence_level'] == 'inferred'
    assert o['direction'] == 'higher' and (o['earlier']['joined'], o['later']['joined']) == (40, 40)
    assert (f['scope']['project'], f['scope']['profile'], f['scope']['model']) == ('alpha', 'coder', 'm')
    assert o['later']['weighted_per_success']['value'] > 2 * o['earlier']['weighted_per_success']['value']
    assert f['impact']['additive'] is False and 'saving' in f['impact']['basis']
    assert 'SECRET-PROMPT-TEXT' not in json.dumps(f)
    # secondary metrics are present and honest about what was not recorded: no tool results here, no cache-write field set
    assert o['later']['tool_calls_per_success']['value'] is None and o['later']['tool_calls_per_success']['n'] == 0
    assert o['later']['wall_s_per_success']['value'] is not None and o['later']['cache_write_per_success']['n'] == 40


def test_f2_a_lower_later_period_is_an_observation_not_an_action():
    s = combine(stratum('a', 40, lambda i: 30_000 + (i % 5) * 100), stratum('b', 40, lambda i: 10_000 + (i % 5) * 100, start=T0 + 10_000))
    (f,) = r16(s)
    assert f['observation']['direction'] == 'lower' and f['status'] == 'observation'


def test_f3_below_minimum_per_period_collects_evidence_not_a_claim():
    (f,) = r16(combine(*drift(n1=20, n2=20)))
    assert f['status'] == 'collect_evidence' and f['evidence_level'] == 'insufficient_evidence' and f['kind'] == 'evidence_collection'
    assert '20 of 30 joined outcomes in the earlier period, 20 of 30 in the later' in f['recommendation']['reason']
    assert 'direction' not in f['observation'] and 'saving' not in json.dumps(f['impact']).lower().replace('not a saving', '')


def test_f4_tiny_sample_names_what_is_missing():
    (f,) = r16(combine(stratum('t', 10, lambda i: 10_000 + i)))
    assert f['observation']['strata_listed'][0]['missing'].startswith('5 of 30 joined outcomes in the earlier')
    assert f['observation']['strata_listed'][0]['needed_per_period'] == outcomes.MIN_RELIABLE_N == op.R16_MIN_N


def test_no_outcomes_is_left_to_r10():
    assert r16(snap(rows=stratum('a', 3, lambda i: 1000)[0])) == []


def test_f5_unknown_usage_is_excluded_and_counted_never_zero():
    base = drift()
    unknown = stratum('u', 15, lambda i: 0, known=False)
    partial_rows, partial_meta, partial_tasks = [], {}, []
    for i in range(3):  # one task = two calls, one of which has unknown usage: a lower bound, so the task is left out
        sid = f'p{i}'
        partial_rows += [row(sid, 0, T0 + i, 10_000), row(sid, 1, T0 + i + 1, 0, known=False)]
        partial_meta[sid] = dict(model='m', cwd=None, root='/repos/alpha', parent=None)
        partial_tasks.append(outcomes._task(f't-{sid}', True, sid=sid))
    with_unknown = r16(combine(*base, unknown, (partial_rows, partial_meta, partial_tasks)))
    (f,) = with_unknown
    (g,) = r16(combine(*base))
    assert f['observation']['excluded']['unknown_usage'] == 15 and f['observation']['excluded']['partially_unknown_usage'] == 3
    assert f['observation']['earlier'] == g['observation']['earlier'] and f['observation']['later'] == g['observation']['later']


def test_f6_mixed_profiles_never_pooled_or_compared():
    mixed_rows, mixed_meta, mixed_tasks = [], {}, []
    for i in range(12):  # one session whose calls are split between two profiles
        sid = f'm{i}'
        mixed_rows += [row(sid, 0, T0 + i, 10_000, profile='coder'), row(sid, 1, T0 + i + 1, 10_000, profile='research')]
        mixed_meta[sid] = dict(model='m', cwd=None, root='/repos/alpha', parent=None)
        mixed_tasks.append(outcomes._task(f't-{sid}', True, sid=sid))
    research = stratum('r', 40, lambda i: 500_000 + (i % 5) * 1_000, profile='research')
    fs = r16(combine(*drift(), (mixed_rows, mixed_meta, mixed_tasks), research))
    (f,) = fs
    assert f['scope']['profile'] == 'coder' and f['observation']['excluded']['mixed_profile_or_model'] == 12
    assert 'research' not in json.dumps(f['observation']['earlier']) and f['observation']['strata'] == 2


def test_f7_no_recorded_project_is_excluded_not_assigned():
    s = combine(stratum('n', 80, lambda i: 10_000 + i, with_meta=False))
    (f,) = r16(s)
    assert f['status'] == 'collect_evidence' and f['observation']['excluded']['no_project'] == 80
    assert f['observation']['strata'] == 0


def test_f8_explicit_labels_split_the_stratum():
    lo = stratum('l', 40, lambda i: 10_000 + (i % 5) * 100, labels={'difficulty': 'easy'})
    hi = stratum('h', 40, lambda i: 30_000 + (i % 5) * 100, labels={'difficulty': 'hard'}, start=T0 + 10_000)
    s = combine(lo, hi)
    fs = r16(s)
    assert [f['status'] for f in fs] == ['collect_evidence']  # two strata of 40: below 30 per half, and never compared with each other


def test_r16_in_full_report_validates_against_schema_and_ranks():
    d = doc_of(combine(*drift()))
    assert errors(d, SCHEMA) == []
    f = next(f for f in d['findings'] if f['rule'] == 'R16')
    assert f['possible_cause'].startswith('Not identified') and f['intervention_risk'] == 'medium'
    assert f['verification']['automatic'] is False


# ---- verification plans -------------------------------------------------------------------------------------------

def rich_doc():
    from tests.test_optimise import busy_snapshot
    d = doc_of(busy_snapshot())
    d16 = doc_of(combine(*drift()))
    d16c = doc_of(combine(stratum('t', 10, lambda i: 10_000 + i)))
    return [d, d16, d16c]


def test_every_rule_has_a_plan_and_every_finding_carries_every_required_key():
    rules = {k.split(':')[0] for k in op.META}
    assert rules == set(op.PLAN), sorted(rules ^ set(op.PLAN))
    seen = set()
    for d in rich_doc():
        for f in d['findings']:
            seen.add(f['rule'])
            v = f['verification']
            assert not [k for k in op.PLAN_KEYS if not v.get(k)], (f['rule'], [k for k in op.PLAN_KEYS if not v.get(k)])
            assert isinstance(v['resource_metrics'], list) and isinstance(v['acceptance_criteria'], list) and isinstance(v['revert_if'], list)
            assert v['automatic'] is False and v['command_plan'] and all(p['automatic'] is False for p in v['command_plan']) or not v['commands']
    assert {'R16', 'R03', 'R01'} <= seen
    for rule in rules:  # also the rules the fixtures above do not fire
        v = op.complete_plan(rule, dict(method='x', automatic=False), 'do the thing')
        assert not [k for k in op.PLAN_KEYS if not v.get(k)], rule
        assert v['suggested_change'] == 'do the thing' and v['requires_owner_approval'] == any(op.approval_reason(c) for c in v['commands'])


def _parser():
    return cli.build_parser()


def _check_command(parser, command):
    """The command's subcommand and every flag must exist in the real CLI parser (placeholders are replaced by a value)."""
    assert command.startswith('tokenscope '), command
    bare = re.sub(r'<[^<>]+>', 'X', command)
    assert not re.search(r'[\'"$&|;<>`\\]', bare), f'shell-unsafe characters: {command}'  # Windows cmd/PowerShell and POSIX safe
    argv = shlex.split(bare)[1:]
    try:
        ns = parser.parse_args(argv)
    except SystemExit as e:
        assert e.code == 0, f'{command}: rejected by the CLI parser'  # --help exits 0
        return argv
    return argv


def _all_commands():
    cmds = set()
    for d in rich_doc():
        for f in d['findings']:
            cmds |= set(f['verification']['commands']) | set(f['inspect'])
            cmds |= {p['command'] for p in f['verification']['command_plan']}
    for p in op.PLAN.values():
        cmds |= set(p['commands'])
    import inspect as _inspect
    src = _inspect.getsource(op)
    # every literal and f-string command in the engine (rules not fired by the fixtures), minus user-facing error messages
    cmds |= {re.sub(r'\{[^}]*\}', '<name>', m) for m in re.findall(r"f?'(tokenscope [a-z][a-z-]*(?: [^':]*)?)'", src)}
    return sorted(c for c in cmds if not c.endswith(':'))


def test_every_suggested_command_exists_in_the_cli():
    parser = _parser()
    cmds = _all_commands()
    assert len(cmds) > 30
    for c in cmds:
        _check_command(parser, c)


def test_command_checker_rejects_unknown_subcommands_and_flags():
    parser = _parser()
    for bad in ('tokenscope outcomes --by profile', 'tokenscope nosuch --json', 'tokenscope eval run --nosuch x', 'tokenscope tools --days 7 && rm x'):
        with pytest.raises(AssertionError):
            _check_command(parser, bad)


def test_commands_that_run_things_need_owner_approval_and_nothing_runs_automatically():
    assert op.approval_reason('tokenscope eval run <suite-file> --label baseline')
    assert op.approval_reason('tokenscope compress-experiment run <experiment-file> --confirm-spend')
    assert op.approval_reason('tokenscope outcome run --id <task-id> -- <test-command>')
    for ok in ('tokenscope tools --days 7 --json', 'tokenscope eval compare <baseline-run-id> <change-run-id>', 'tokenscope compress-experiment plan <experiment-file>'):
        assert op.approval_reason(ok) is None
    d = op.complete_plan('R01', dict(method='m', automatic=False))
    run = [p for p in d['command_plan'] if p['command'].startswith('tokenscope eval run')]
    assert run and all(p['requires_owner_approval'] and p['approval_reason'] for p in run) and d['requires_owner_approval'] is True
    assert all(p['automatic'] is False for p in d['command_plan'])
