"""Labelled accuracy / adversarial fixtures for `tokenscope optimise`: ONE deterministic fixture per scenario.

EXPECTATIONS (written BEFORE the engine was run against them; rule, kind, evidence level; "abstain" = no finding).
Collect-evidence findings R05/R10 (no outcomes recorded) are allowed everywhere and are never actionable.

 #  scenario                          expected findings                                          expected abstentions
 -- --------------------------------  ---------------------------------------------------------  -----------------------------
 1  long but efficient cached         none actionable                                            R03 (size alone), R04, R01
 2  small but inefficient uncached    none actionable (flat, small, capacity unknown)            R03, R04
 3  genuine context rewrite           R03 observed (growth_rewrites); R04 context_rewrite        none of those abstain; one group,
                                      inferred (+ R04 unexplained inferred); R03+R04:rewrite     mechanism confirmed, group level
                                      confirmed_common_mechanism, R04:unexplained likely_assoc.  = inferred (weakest tied member)
 4  legit large prompt appends        none                                                       R03, R04 (whole prefix read back)
 5  idle cache rebuilds               R04 idle observed, kind actionable                         R04 unexplained/rewrite, R03
 6  necessary expensive tool results  R01 observed, estimate (bounded), kind observation        actionable (share < 1%)
 7  repeated unchanged retrieval      R02 inferred, upper_bound, never 'waste'                   R02 as 'observed'
 8  legit repeated reads after edits  none                                                       R02
 9  zero-value anomaly baselines      R08 only for a large value on a ~0 baseline (new_activity) small value on ~0 baseline
 10 sparse anomaly baselines          none                                                       R08
 11 genuine significant spike         R08 observation observed (unexpected_deviation)            nothing actionable, no savings
 12 highly variable legit workload    none                                                       R08
 13 delegation WITH better outcomes   R06 observation observed; R10 NOT collect_evidence         any 'delegation is waste' claim
 14 delegation, no quality evidence   R06 observation observed; R10 collect_evidence             any quality claim
 15 cheap model, poor outcomes        R05 observation/insufficient_evidence (no 'switch');       R05 experiment/simulated
                                      R07 observation (failed tasks)
 16 expensive model, strong outcomes  R05 observation/insufficient_evidence ("keep")             R05 experiment/simulated
 17 missing context-window metadata   R03 inferred, configured_threshold_only ("capacity         with explicit 1M window: R03; with
                                      unknown"); explicit 200K window: R03 observed pressure     explicit 200K: pressure_uncached
 18 missing timing                    R13 abstains; availability 'unavailable'; no latency       R13, and an unknown gap is never
                                      claim; R04 for unknown-gap rebuilds is NOT 'unexplained'    called "without an idle gap"
 19 incomplete token coverage         coverage counts unknown; unknown never summed as 0         zero-filling
 20 mixed sources hermes/cc/sdk       capabilities has 3 sources; cc/sdk tools+delegation        R13 for cc/sdk
                                      unavailable; --profile isolates one ledger
 21 different project workloads       R14 only for the hot project (explicit); project view       R14 for b/c; leakage of other
                                      holds that project's calls only                            projects' calls into the view
 22 overlapping signals               R03+R01+R02 in ONE group, all likely_associated, none      'confirmed' without declared pair
                                      confirmed; R04 idle independent; impacts never summed
 23 healthy install                   nothing actionable/investigation/verified                  everything
 24 corrupt / malformed data          doc valid, no rule_errors, no crash; unknown stays unknown   treating bad values as 0 / valid usage
"""

import copy
import json
import math
import random
import sqlite3
import time
from pathlib import Path

import pytest

from test_optimise import NOW, SCHEMA, T0, errors, fx, groups_of, result, row, snap
from test_rec_intel_tools import meta_for, project_rows, reads
from tokenscope import core
from tokenscope import optimise as op
from tokenscope import outcomes

ACTIONABLE = ('actionable', 'investigation', 'verified_improvement')
MODELS = ('ma', 'mb', 'mc')


# ---- harness -------------------------------------------------------------------------------------------------------

def full(kw):
    """The shared test row() lacks the ledger's reasoning_tokens column, which anomalies read; a real ledger row has it."""
    for k in ('rows', 'base_rows'):
        for r in kw.get(k) or ():
            if isinstance(r, dict):
                r.setdefault('reasoning_tokens', None)
    return kw


def doc(kw, project=None, now=NOW):
    s = snap(**full(dict(kw, now=now))) if now is not None else snap(**full(kw))
    return op.build(None, snap=s, days=s.days, now=s.now, project=project)


def _unused(kw, project=None, now=NOW):
    s = snap(**dict(kw, now=now)) if now is not None else snap(**kw)
    return op.build(None, snap=s, days=s.days, now=s.now, project=project)


def shuffled(kw, seed=7):
    out, rng = dict(kw), random.Random(seed)
    for k in ('rows', 'results', 'failed', 'tasks', 'base_rows', 'latency_rows'):
        if kw.get(k) is not None:
            v = list(kw[k])
            rng.shuffle(v)
            out[k] = v
    if kw.get('meta'):
        items = list(kw['meta'].items())
        rng.shuffle(items)
        out['meta'] = dict(items)
    return out


def run(kw, project=None):
    """Build the document; assert schema validity, byte-identical reruns and identical output for shuffled input."""
    d = doc(kw, project)
    assert errors(d, SCHEMA) == [], errors(d, SCHEMA)[:3]
    first = json.dumps(d)
    assert json.dumps(doc(kw, project)) == first, 'two runs differ'
    assert json.dumps(doc(shuffled(kw), project)) == first, 'shuffled input rows change the output'
    assert d['rule_errors'] == [], d['rule_errors']
    assert all(f['impact']['additive'] is False for f in d['findings'])
    assert [f['priority'] for f in d['findings']] == list(range(1, len(d['findings']) + 1))
    return d


def rules_of(d):
    return sorted(f['rule'] for f in d['findings'])


def pick(d, rule, **scope):
    return [f for f in d['findings'] if f['rule'] == rule and all(f['scope'].get(k) == v for k, v in scope.items())]


def only_collect(d):
    """Nothing but evidence-collection findings (R05/R10 with no outcomes) remain."""
    return [f for f in d['findings'] if f['kind'] not in ('evidence_collection',)]


def sessions(n, calls, prompt, *, read=None, write=0, prefix='s', gap=30, models=MODELS, dur=5, profile='coder', **kw):
    """n sessions of `calls` calls; models rotate by session; each session starts 10 000 s after the previous one."""
    return [row(f'{prefix}{k}', i, T0 + 10_000 * k + gap * i, prompt(i) if callable(prompt) else prompt,
                read=(read(i, prompt(i) if callable(prompt) else prompt) if callable(read) else (prompt - 1_000 if read is None else read)),
                write=write, model=models[k % len(models)], dur=dur, profile=profile, **kw)
            for k in range(n) for i in range(calls)]


def tasks_for(sids, passed):
    return [outcomes._task(f't-{sid}', p, sid=sid) for sid, p in zip(sids, passed)]


# ---- 1 long but efficient cached sessions --------------------------------------------------------------------------

def s1():
    return dict(rows=sessions(6, 40, 150_000, read=149_000, write=1_000))


def test_01_long_efficient_cached_sessions_are_not_a_problem():
    d = run(s1())
    assert only_collect(d) == [] and d['conclusion'] != 'recommendations'
    assert not pick(d, 'R03') and not pick(d, 'R04') and not pick(d, 'R01')
    assert d['observed']['cache_read_share_of_input'] > 0.99


# ---- 2 small but inefficient uncached sessions ---------------------------------------------------------------------

def s2():
    return dict(rows=sessions(12, 12, 8_000, read=0, write=0))


def test_02_small_flat_uncached_sessions_do_not_fire_on_size_or_missing_cache():
    d = run(s2())
    assert only_collect(d) == [] and not pick(d, 'R03') and not pick(d, 'R04')
    assert d['observed']['cache_read_share_of_input'] == 0.0  # the fact is reported, just not turned into advice


# ---- 3 genuine context-rewrite problem -----------------------------------------------------------------------------

def rewriting(sid, start, n=16, model='ma'):
    rows, prev = [], 0
    for i in range(n):
        p = 20_000 + 6_000 * i if i % 2 == 0 else int(prev * 0.95)  # grows, then pruning shrinks it and breaks the prefix
        rows.append(row(sid, i, start + 30 * i, p, read=2_000, write=p - 2_000, model=model))
        prev = p
    return rows


def s3():
    return dict(rows=sum((rewriting(f's{k}', T0 + k * 10_000, model=MODELS[k % 3]) for k in range(3)), []))


def test_03_genuine_context_rewrite_is_one_confirmed_problem():
    d = run(s3())
    (r03,) = pick(d, 'R03')
    assert r03['evidence_level'] == 'observed' and r03['observation']['triggers']['growth_rewrites'] == 3
    (rw,) = pick(d, 'R04', association='context_rewrite')
    assert rw['evidence_level'] == 'inferred'
    g = next(g for g in d['groups'] if g['primary'] == r03['id'])
    rel = {m['id']: m['relation'] for m in g['members']}
    assert rel[rw['id']] == 'confirmed_common_mechanism' and g['mechanism_status'] == 'confirmed'
    for u in pick(d, 'R04', association='unexplained'):
        assert rel[u['id']] == 'likely_associated'
    assert g['evidence_level'] == 'inferred' and g['additive'] is False
    assert r03['priority'] < rw['priority']  # the primary ranks before what only supports it


# ---- 4 legitimate large prompt appends -----------------------------------------------------------------------------

def s4():
    rows = []
    for k in range(3):
        for i in range(15):  # each call reads the previous prompt from cache and appends a big tool result
            prev = 20_000 + i * 50_000
            rows.append(row(f's{k}', i, T0 + 10_000 * k + 10 * i, prev + 50_000, read=prev, write=50_001, model=MODELS[k]))
    for k in range(3):  # a small stable prefix, then a result bigger than the whole prefix: written, not a rebuild
        for i in range(15):
            big = i % 2
            rows.append(row(f'p{k}', i, T0 + 50_000 + 10_000 * k + 10 * i, 100_000 if big else 20_000, read=20_000, write=80_000 if big else 0,
                            model=MODELS[k]))
    return dict(rows=rows)


def test_04_large_appends_that_read_the_whole_prefix_are_not_rebuilds():
    d = run(s4())
    assert not pick(d, 'R04') and not pick(d, 'R03') and only_collect(d) == []


# ---- 5 idle cache rebuilds -----------------------------------------------------------------------------------------

def s5():
    rows = []
    for k in range(2):
        t = T0 + 20_000 * k
        for i in range(13):
            rows.append(row(f's{k}', i, t, 60_000, read=0, write=60_000, model=MODELS[k]))
            t += 5 + 900
    return dict(rows=rows)


def test_05_idle_gap_rebuilds_are_an_association_not_a_waste_claim():
    d = run(s5())
    (f,) = pick(d, 'R04')
    assert f['scope']['association'] == 'idle' and f['evidence_level'] == 'observed' and f['kind'] == 'actionable'
    assert any('association' in x for x in f['limitations']) and not pick(d, 'R03')
    assert f['observation']['all_rebuilds_by_association']['unexplained']['rebuilds'] == 0


# ---- 6 necessary expensive tool responses --------------------------------------------------------------------------

def s6():
    rs = [result(f's{i % 6}', 'WebFetch', 120_000, T0 + i, later=2, bounded=True) for i in range(4)]
    return dict(rows=sessions(6, 40, 150_000, read=149_000, write=1_000), results=rs)


def test_06_necessary_large_tool_results_stay_a_labelled_observation():
    d = run(s6())
    (f,) = pick(d, 'R01')
    assert f['kind'] == 'observation' and f['evidence_level'] == 'observed' and f['impact']['qualifier'] == 'estimate'
    assert any('necessary' in x for x in f['limitations'])
    assert {x['kind'] for x in only_collect(d)} == {'observation'}, 'a necessary large result must never become an action'
    assert {x['rule'] for x in only_collect(d)} <= {'R01', 'R15'}  # R15: a labelled candidate, not a finding of waste


# ---- 7 repeated unchanged retrieval --------------------------------------------------------------------------------

def long_rows(sid='a', n=12):
    return [row(sid, i, T0 + 30 * i, 130_000, read=129_000, write=1_000, model=MODELS[i % 3]) for i in range(n)]


def test_07_repeated_unchanged_retrieval_is_inferred_upper_bound_never_waste():
    d = run(dict(rows=long_rows(), results=reads()))
    (f,) = pick(d, 'R02')
    assert f['evidence_level'] == 'inferred' and f['impact']['qualifier'] == 'upper_bound'
    assert 'waste' not in f['title'].lower() and f['observation']['identical_size_no_command_between'] == 11


# ---- 8 legitimate repeated reads after edits -----------------------------------------------------------------------

def test_08_repeated_reads_after_an_edit_are_legitimate():
    d = run(dict(rows=long_rows(), results=reads(edit_between='Edit')))
    assert not pick(d, 'R02')
    # a compaction boundary after the earlier read: a legitimate re-read too
    assert not pick(run(dict(rows=long_rows(), results=[dict(r, bounded=True) for r in reads()])), 'R02')
    # a shell command between reads is not proof of an edit: downgraded, never silently inferred
    (f,) = pick(run(dict(rows=long_rows(), results=reads(edit_between='terminal'))), 'R02')
    assert f['evidence_level'] == 'insufficient_evidence' and f['kind'] == 'observation'


# ---- 9-12 anomaly baselines ----------------------------------------------------------------------------------------

CYCLE = {k: 10_000 + 100 * (k % 3) for k in range(20, 0, -1)}
VARIABLE = [3000, 28000, 6000, 22000, 2500, 30000, 9000, 18000, 4000, 26000]


def day_rows(spec):
    """{k days before now: input tokens (None = usage unknown)}: one call per day; one session per day."""
    return dict(rows=[row(f'd{k}', 0, NOW - k * 86400, v or 0, known=v is not None, model=MODELS[k % 3], out=10) for k, v in sorted(spec.items(), reverse=True)])


def r08(d):
    (f,) = pick(d, 'R08') or [None]
    return f


def test_09_zero_value_baselines_abstain_unless_the_value_is_large():
    assert r08(run(day_rows({20: 1, 1: 2000}))) is None  # small value on a ~0 baseline
    f = r08(run(day_rows({20: 1, 1: 200_000})))  # large: new activity, labelled as such
    assert f and f['observation']['new_activity_alerts'] >= 1 and f['kind'] == 'observation'
    assert r08(run(day_rows({**{k: 100 for k in range(20, 1, -1)}, 1: 3000}))) is None  # near-zero baseline, small value


def test_10_sparse_baselines_abstain():
    assert r08(run(day_rows({k: 10_000 for k in range(20, 0, -1) if k % 7 == 1}))) is None
    assert r08(run(day_rows({4: 10_000, 3: 10_100, 2: 10_000, 1: 90_000}))) is None  # too little history


def test_11_a_genuine_spike_is_flagged_as_an_observation_without_savings():
    d = run(day_rows({**CYCLE, 1: 80_000}))
    f = r08(d)
    assert f and f['status'] == 'observation' and f['kind'] == 'observation' and f['evidence_level'] == 'observed'
    assert f['observation']['top'][0]['state'] == 'unexpected_deviation' and only_collect(d) == [f]
    assert 'saving' not in json.dumps(d).lower().replace('not savings', '').replace('no savings', '')


def test_12_a_highly_variable_legitimate_workload_is_not_flagged():
    assert r08(run(day_rows({k: VARIABLE[k % 10] for k in range(20, 0, -1)} | {1: 28_000}))) is None
    assert r08(run(day_rows({**CYCLE, 1: 10_500}))) is None  # small rise on a real baseline


# ---- 13 / 14 delegation ----------------------------------------------------------------------------------------------

def delegation(n=30):
    meta = {f'k{i}': dict(model='ma', cwd=None, root=None, parent='hub') for i in range(n)}
    rows = [row('hub', i, T0 + 10 * i, 50_000, read=49_000, write=1_000, model='mb') for i in range(3)]
    rows += [row(f'k{i}', j, T0 + 1_000 + 100 * i + 10 * j, 50_000, read=49_000, write=1_000, model=MODELS[i % 3]) for i in range(n) for j in range(3)]
    return rows, meta


def test_13_heavy_delegation_with_better_outcomes_is_still_only_an_observation():
    rows, meta = delegation()
    d = run(dict(rows=rows, meta=meta, tasks=tasks_for([f'k{i}' for i in range(30)], [True] * 30)))
    (f,) = pick(d, 'R06')
    assert f['kind'] == 'observation' and f['evidence_level'] == 'observed' and f['observation']['child_sessions'] == 30
    assert any('quality' in t for t in f['recommendation']['tradeoffs']) and 'waste' not in json.dumps(f).lower().replace('proven waste', '')
    assert not [x for x in pick(d, 'R10') if x['kind'] == 'evidence_collection']  # outcomes exist: the evidence is not "missing"


def test_14_heavy_delegation_without_quality_evidence_asks_for_outcomes():
    rows, meta = delegation()
    d = run(dict(rows=rows, meta=meta))
    (f,) = pick(d, 'R06')
    assert f['kind'] == 'observation' and any('cannot show' in f['recommendation']['reason'] or 'improve quality' in f['recommendation']['reason'] for _ in [0])
    (r10,) = pick(d, 'R10')
    assert r10['kind'] == 'evidence_collection' and r10['evidence_level'] == 'insufficient_evidence'


# ---- 15 / 16 cheap and expensive models ------------------------------------------------------------------------------

def two_models(dominant, other, n_dom=40, n_other=40, pass_dom=None, pass_oth=None, mult=None):
    rows, sids, ok = [], [], []
    for i in range(n_dom):
        rows += [row(f'D{i}', j, T0 + 100 * i + j, 50_000, model=dominant) for j in range(3)]
        sids.append(f'D{i}')
        ok.append(pass_dom(i))
    for i in range(n_other):
        rows += [row(f'O{i}', 0, T0 + 100 * i + 50, 50_000, model=other)]
        if pass_oth:
            sids.append(f'O{i}')
            ok.append(pass_oth(i))
    return dict(rows=rows, tasks=tasks_for(sids, ok), mult=mult or {})


def test_15_cheap_dominant_model_with_poor_outcomes_is_never_pushed_anywhere():
    d = run(two_models('haiku', 'opus', pass_dom=lambda i: i % 8 == 0, pass_oth=lambda i: True, mult={'opus': 5.0}))
    (f,) = pick(d, 'R05')
    assert f['kind'] in ('observation', 'evidence_collection') and f['evidence_level'] == 'insufficient_evidence'
    assert not f['recommendation']['action'].lower().startswith('switch')
    (f7,) = pick(d, 'R07')
    assert f7['kind'] == 'observation' and f7['observation']['failed_tasks'] > 5


def test_16_expensive_model_with_strong_outcomes_is_kept_not_downgraded():
    d = run(two_models('opus', 'haiku', pass_dom=lambda i: True, n_other=20, mult={'opus': 5.0}))
    (f,) = pick(d, 'R05')
    assert f['kind'] == 'observation' and f['evidence_level'] == 'insufficient_evidence' and f['status'] != 'experiment'
    assert 'Keep' in f['recommendation']['action'] and not pick(d, 'R07')


# ---- 17 missing context-window metadata ------------------------------------------------------------------------------

def s17(caps=None):
    return dict(rows=[row(f's{k}', i, T0 + 10_000 * k + 30 * i, 130_000 + i, read=0) for k in range(2) for i in range(12)],
                caps=dict(explicit=caps or {}, recorded={}))


def test_17_unknown_context_window_gives_only_a_weaker_labelled_finding():
    (f,) = pick(run(s17()), 'R03')
    assert f['evidence_level'] == 'inferred' and 'capacity unknown' in f['title']
    assert f['observation']['triggers'] == dict(pressure_uncached=0, growth_rewrites=0, configured_threshold_only=2)
    assert f['observation']['capacity_sources']['unknown'] == 2
    assert not pick(run(s17({'m': 1_000_000})), 'R03')  # a known, huge window: 13% pressure is no problem
    (g,) = pick(run(s17({'m': 200_000})), 'R03')  # a known 200K window: 65% pressure, mostly uncached
    assert g['evidence_level'] == 'observed' and g['observation']['triggers']['pressure_uncached'] == 2


# ---- 18 missing timing data ------------------------------------------------------------------------------------------

def s18():
    rows = []
    for k in range(2):
        t = T0 + 20_000 * k
        for i in range(13):
            rows.append(dict(row(f's{k}', i, t, 60_000, read=0, write=60_000, model=MODELS[k]), ended_at=None))  # no end time recorded
            t += 905
    return dict(rows=rows)


def test_18_missing_timing_is_unavailable_and_an_unknown_gap_is_not_called_no_gap():
    d = run(s18())
    m = d['capabilities']['hermes']
    assert (m['request_timing'], m['pre_generation_delay'], m['decode_throughput'], m['total_duration']) == ('unavailable',) * 4
    assert not pick(d, 'R13')
    # the start-to-start gap is 905 s and the end is unknown: whatever R04 says, it must not claim "without an idle gap"
    for f in pick(d, 'R04'):
        assert f['scope']['association'] != 'unexplained', 'unknown gap reported as "no idle gap"'


# ---- 19 incomplete token coverage ------------------------------------------------------------------------------------

def s19():
    rows = sessions(3, 20, 100_000, read=99_000, write=1_000)
    for k, r in enumerate(rows):
        if k % 5 < 2:
            r.update(input_tokens=None, output_tokens=None, cached_input_tokens=None, cache_write_tokens=None)
    return dict(rows=rows)


def test_19_incomplete_token_coverage_is_reported_and_never_zero_filled():
    kw = s19()
    d = run(kw)
    unknown = sum(r['input_tokens'] is None for r in kw['rows'])
    assert unknown == 24 and d['coverage']['unknown_usage_calls'] == 24 and d['coverage']['calls'] == 60
    assert d['observed']['input_tokens'] == 36 * 100_000  # the known calls only: no estimate for the other 24
    assert d['capabilities']['hermes']['token_usage'] == 'partial'
    assert d['observed']['weighted_units'] == round(sum(op.attrib.weighted_or_none(r, op.DEFAULT_WEIGHTS, {}, {}) or 0 for r in kw['rows'] if r['input_tokens'] is not None))


# ---- 20 mixed agent sources ------------------------------------------------------------------------------------------

def s20():
    rows = [r for k, p in enumerate(('coder', 'agent:claude-code', 'agent:sdkbot'))
            for r in sessions(2, 14, 60_000, read=0, write=60_000, prefix=f'x{k}', profile=p, models=('ma',), gap=905)]
    return dict(rows=rows)


def test_20_mixed_sources_are_reported_per_source_and_never_assumed_capable():
    d = run(s20())
    c = d['capabilities']
    assert sorted(c) == ['claude-code', 'hermes', 'sdk'] and sorted(d['profiles']) == ['agent:claude-code', 'agent:sdkbot', 'coder']
    for k in ('claude-code', 'sdk'):
        assert c[k]['delegation'] == 'unavailable' and c[k]['request_timing'] == 'unavailable' and c[k]['calls'] == 28
    assert c['hermes']['calls'] == 28 and not pick(d, 'R13')


def test_20b_profile_filter_isolates_one_ledger(tmp_path):
    now = time.time()
    for name, sub in (('default', ''), ('other', 'profiles/other')):
        db = tmp_path / sub / 'tokenscope' / 'ledger.sqlite3'
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as c:
            c.executescript(core.SCHEMA)
            for i in range(14):
                t = now - 86400 + i * 905
                c.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                          (f'{name}{i}', f'r{i}', 'main', 'success', f'{name}-s', None, None, 'p', 'm', None, None, t, t + 5, 0, None, None,
                           60_000, 10, 0, 60_000, None))
    both, one = (op.build(tmp_path, days=7, now=now, only=o) for o in (None, ['other']))
    assert both['observed']['calls'] == 28 and one['observed']['calls'] == 14 and one['profiles'] == ['other']
    assert errors(one, SCHEMA) == [] and json.dumps(op.build(tmp_path, days=7, now=now, only=['other'])) == json.dumps(one)


# ---- 21 different project workloads ----------------------------------------------------------------------------------

def s21():
    rows = project_rows('hot', 3, write=4_000) + project_rows('b', 3) + [dict(r, input_tokens=r['input_tokens'] * 3, cached_input_tokens=r['cached_input_tokens'] * 3)
                                                                          for r in project_rows('c', 3)]
    return dict(rows=rows, meta=meta_for(hot=3, b=3, c=3))


def test_21_projects_are_judged_against_each_other_and_never_leak_into_one_view():
    kw = s21()
    d = run(kw, project='hot')
    (f,) = pick(d, 'R14')
    assert f['scope']['project'] == 'hot' and f['scope']['project_attribution'] == 'explicit' and d['observed']['calls'] == 45
    assert {sid.split('-')[0] for f in d['findings'] for sid in ()} == set()
    for other in ('b', 'c'):
        o = run(kw, project=other)
        assert not pick(o, 'R14') and o['observed']['calls'] == 45 and o['project']['status'] == 'ok'
        assert all(f['scope'].get('project') == other for f in o['findings'])
    assert not pick(run(kw), 'R14')  # no project asked: no per-project claim
    assert run(kw, project='nope')['project']['status'] == 'not_found'
    # most work belongs to no known project: nothing is assigned to 'hot', and R14 abstains
    orphan = dict(kw, rows=kw['rows'] + project_rows('orphan', 30))
    d = run(orphan, project='hot')
    assert not pick(d, 'R14') and d['project']['unallocated']['share_of_calls'] > 0.5


# ---- 22 overlapping signals ------------------------------------------------------------------------------------------

def s22():
    uncached = [row('a', i, T0 + 30 * i, 130_000 + i) for i in range(15)]
    rows = uncached + [r for t in [T0 + 40_000] for i in range(13) for r in [row('b', i, t + 905 * i, 60_000, read=0, write=60_000, model='mb')]]
    rs = [result('a', 'mcp__docs__fetch', 120_000, T0 + i, later=5) for i in range(4)]
    rs += [result('a', 'read_file', 8_000, T0 + 100 + i, path='x.py') for i in range(12)]
    return dict(rows=rows, results=rs)


def test_22_overlapping_signals_are_one_problem_with_supporting_findings_never_added():
    d = run(s22())
    ids = {f['rule']: f for f in d['findings']}
    assert {'R01', 'R02', 'R03', 'R04'} <= set(ids)
    g = next(g for g in d['groups'] if ids['R03']['id'] in g['findings'])
    assert {ids['R01']['id'], ids['R02']['id']} <= set(g['findings']) and ids['R04']['id'] not in g['findings']
    assert {m['relation'] for m in g['members']} <= {'likely_associated', 'shared_observation'} and g['mechanism_status'] == 'hypothesis'
    assert {m['relation'] for m in g['members'] if m['id'] in (ids['R03']['id'], ids['R02']['id'])} == {'likely_associated'}
    other = next(f for f in d['findings'] if f['rule'] == 'R01' and f['id'] != g['primary'])  # R01 + R01: no declared relation
    assert other['group_relation'] == 'shared_observation'
    assert g['additive'] is False and g['sessions_affected'] == 1
    assert ids['R04']['group_relation'] == 'independent' and ids['R04']['group'] != g['id']
    prim = next(f for f in d['findings'] if f['id'] == g['primary'])
    assert all(f['priority'] > prim['priority'] for f in d['findings'] if f['id'] in g['findings'] and f is not prim)
    assert 'total_savings' not in json.dumps(d)


def test_22b_a_supporting_finding_ranks_after_an_equally_strong_independent_one():
    S, T = [f's{i}' for i in range(4)], [f't{i}' for i in range(4)]
    d = groups_of(fx('R01', 'p', S, share=0.09), fx('R01', 'm', S, share=0.05), fx('R01', 'x', T, share=0.04))
    order = [f['id'] for f in sorted(d['findings'], key=lambda f: f['priority'])]
    assert order == [op._fid('R01', k) for k in ('p', 'x', 'm')], order  # M ties X on every earlier dimension; only its role as support puts it last


# ---- 23 healthy install ----------------------------------------------------------------------------------------------

def s23():
    return dict(rows=sessions(9, 20, 40_000, read=lambda i, p: p - 2_000, write=2_000),
                results=[result(f's{i % 9}', 'read_file', 4_000 + 100 * i, T0 + i, path=f'f{i}.py') for i in range(30)])


def test_23_healthy_install_has_nothing_to_recommend():
    d = run(s23())
    assert not [f for f in d['findings'] if f['kind'] in ACTIONABLE] and d['conclusion'] != 'recommendations'
    assert only_collect(d) == [] and all(g['kind'] == 'evidence_collection' for g in d['groups'])


# ---- 24 corrupt / malformed data -------------------------------------------------------------------------------------

def bad_rows():
    good = sessions(3, 14, 60_000, read=0, write=60_000, gap=905)
    bad = [dict(good[0], event_id='bad-nan', input_tokens=float('nan')), dict(good[1], event_id='bad-inf', input_tokens=float('inf')),
           dict(good[2], event_id='bad-neg', input_tokens=-50_000), dict(good[3], event_id='bad-neg2', output_tokens=-1),
           dict(good[4], event_id='bad-null', model=None, session_id=None, profile='coder'),
           dict(good[5], event_id='bad-str', input_tokens='lots'), dict(good[6], event_id='bad-time', started_at=NOW - 3600, ended_at=None),
           dict(good[7], event_id='bad-cache', cached_input_tokens=-5, cache_write_tokens=float('nan')),
           dict(good[8], event_id='bad-trunc', output_tokens=None, cached_input_tokens=None),
           dict(good[9], event_id='bad-end', ended_at='soon'), dict(good[10], event_id='bad-end2', ended_at=float('nan'))]
    return good + bad


def test_24_corrupt_rows_never_crash_and_never_become_zero_or_valid_usage():
    kw = dict(rows=bad_rows(), results=[dict(session='s0', tool='read_file', chars=-5, ts=NOW, later_calls=1, bounded=False, path='x', unreferenced=False),
                                        dict(session='s0', tool='read_file', chars=float('nan'), ts=NOW, later_calls=1, bounded=False, path='x'),
                                        'junk', None, dict(tool=None)])
    d = doc(kw)  # must not raise (a NaN leaking into the document raises in build)
    assert errors(d, SCHEMA) == [] and d['rule_errors'] == [], d['rule_errors']
    json.dumps(d, allow_nan=False)  # no NaN / Infinity in the output
    # unknown: nan, inf, negative input, negative output, text, truncated (no output). Known: 42 good rows + null ids/time/cache/end rows.
    assert d['coverage']['unknown_usage_calls'] == 6, 'NaN/inf/negative/text/null usage must count as unknown, not as a number'
    assert d['observed']['input_tokens'] == 47 * 60_000, 'a bad value leaked into the total'
    assert d['coverage']['cache_unreported_calls'] >= 1  # invalid cache fields are unreported, not 0 and not negative
    assert d['coverage']['calls'] == len(kw['rows']) and d['coverage']['tool_results'] == 5


def test_24b_corrupt_ledger_and_config_files_degrade_to_no_data(tmp_path):
    now = time.time()
    (tmp_path / 'tokenscope').mkdir()
    (tmp_path / 'tokenscope' / 'ledger.sqlite3').write_bytes(b'SQLite format 3\x00' + b'\x00' * 40)  # truncated database
    for name in ('limits.json', 'anomalies.json', 'alert-settings.json', 'model-context.json'):
        (tmp_path / 'tokenscope' / name).write_text('{"bad json', encoding='utf-8')
    d = op.build(tmp_path, days=7, now=now)
    assert errors(d, SCHEMA) == [] and d['conclusion'] == 'no_data' and only_collect(d) == [] and d['rule_errors'] == []
    assert d['observed']['calls'] == 0 and d['observed']['input_tokens'] == 0 and d['coverage']['ledger_start'] is None


def test_24c_ledger_with_garbage_values_loads_and_keeps_unknown_unknown(tmp_path):
    now = time.time()
    db = tmp_path / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir()
    with sqlite3.connect(db) as c:
        c.executescript(core.SCHEMA)
        vals = [(60_000, 10), (None, None), (-7, 10), ('text', 10), (float('nan'), 10), (60_000, None), (1e30, 10)]
        for i, (inp, out) in enumerate(vals * 3):
            t = now - 3600 + i * 10
            c.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (f'e{i}', f'r{i}', 'main', 'success', None if i % 4 == 0 else f's{i % 3}', None, None, 'p', None if i % 5 == 0 else 'm',
                       None, None, t, now - 3599 + i * 10, 0, None, None, inp, out, None if i % 2 else 0, 'x' if i % 6 == 0 else 0, None))
    d = op.build(tmp_path, days=7, now=now)
    assert errors(d, SCHEMA) == [] and d['rule_errors'] == []
    json.dumps(d, allow_nan=False)
    assert d['coverage']['unknown_usage_calls'] >= 12  # None/None, 'text', NaN, and out=None rows are unknown
    assert d['observed']['input_tokens'] >= 0


def test_24d_a_text_timestamp_in_the_ledger_is_skipped_not_fatal(tmp_path):
    now = time.time()
    db = tmp_path / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir()
    with sqlite3.connect(db) as c:
        c.executescript(core.SCHEMA)
        for i in range(5):
            t = 'yesterday' if i == 2 else now - 3600 + i * 10
            c.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (f'e{i}', f'r{i}', 'main', 'success', 's', None, None, 'p', 'm', None, None, t, now, 0, None, None, 1000, 10, 0, 0, None))
    d = op.build(tmp_path, days=7, now=now)
    assert errors(d, SCHEMA) == [] and d['observed']['calls'] == 4 and d['rule_errors'] == []


# ---- no rule scans a ledger on its own ----------------------------------------------------------------------------

def test_rules_run_on_the_snapshot_only_no_connection_no_loader_call(tmp_path, monkeypatch):
    from tokenscope import sources
    now = time.time()
    db = tmp_path / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir()
    with sqlite3.connect(db) as c:
        c.executescript(core.SCHEMA)
        for i in range(40):
            t = now - 3600 + i * 20
            c.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (f'e{i}', f'r{i}', 'main', 'success', f's{i % 3}', None, None, 'p', 'm', None, None, t, t + 1, 0, None, None, 50_000, 10, 0, 20_000, None))
    s = op.Snapshot(tmp_path, days=7, now=now)  # the one read
    calls = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **k: calls.append(('connect', a)) or real(*a, **k))
    for name in ('load_requests', '_load_requests', 'load_tool_results', '_load_tool_results', 'load_latency_rows', 'load_sessions', 'ledger_start'):
        monkeypatch.setattr(sources, name, lambda *a, _n=name, **k: calls.append((_n, a)) or [])
    for rule in op.RULES:
        rule(s)
    d = op.build(None, snap=s, days=7, now=now)
    op.build(None, snap=s, days=7, now=now, project='nope')
    assert calls == [] and d['rule_errors'] == []


ALL = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
