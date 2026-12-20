"""`tokenscope optimise`: rules, evidence gates, ranking, contract, surfaces and adversarial input (docs/recommendations.md)."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tokenscope import optimise as op
from tokenscope import outcomes

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / 'schemas' / 'recommendations.json').read_text(encoding='utf-8'))
NOW = 1_800_000_000.0
T0 = NOW - 3 * 86400


def row(sid, i, start, prompt, read=0, write=0, out=100, kind='main', profile='coder', model='m', known=True, dur=5, **kw):
    return dict(event_id=f'{sid}-{i}', kind=kind, session_id=sid, profile=profile, model=model, started_at=start,
                ended_at=start + dur, input_tokens=prompt if known else None, output_tokens=out if known else None,
                cached_input_tokens=read if known else None, cache_write_tokens=write if known else None,
                retry_count=kw.get('retry', 0), outcome='success', error_type=None)


def result(sid, tool, chars, ts, later=3, path=None, bounded=False, unref=False):
    return dict(session=sid, tool=tool, chars=chars, ts=ts, later_calls=later, bounded=bounded, path=path, unreferenced=unref)


def snap(**kw):
    kw.setdefault('now', NOW)
    return op.Snapshot.of(**kw)


def long_session(sid, n=12, start=T0, prompt=130_000, profile='coder', model='m'):
    """n calls above the 120K hand-off threshold, each reading the previous prefix from cache (no rebuild)."""
    return [row(sid, i, start + 30 * i, prompt + i, read=prompt - 1_000, write=1_000, profile=profile, model=model)
            for i in range(n)]


# ---- schema check (no third-party validator; same approach as the published-schema tests) --------------------------

def is_type(v, name):
    if name in ('number', 'integer'):
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        return ok and (name == 'number' or isinstance(v, int))
    return isinstance(v, {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}[name])


def errors(v, s, root=SCHEMA, path='$'):
    if '$ref' in s:
        node = root
        for part in s['$ref'].lstrip('#/').split('/'):
            node = node[part]
        return errors(v, node, root, path)
    out = []
    if 'const' in s and v != s['const']:
        return [f'{path}: {v!r} != {s["const"]!r}']
    if 'enum' in s and v not in s['enum']:
        return [f'{path}: {v!r} not in enum']
    if 'type' in s:
        kinds = [s['type']] if isinstance(s['type'], str) else s['type']
        if not any(is_type(v, k) for k in kinds):
            return [f'{path}: expected {kinds}, got {type(v).__name__}']
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if not math.isfinite(v):
            out.append(f'{path}: non-finite')
        if 'minimum' in s and v < s['minimum'] or 'maximum' in s and v > s['maximum']:
            out.append(f'{path}: {v} out of range')
        if 'exclusiveMinimum' in s and v <= s['exclusiveMinimum']:
            out.append(f'{path}: {v} not above {s["exclusiveMinimum"]}')
    if isinstance(v, str) and 'pattern' in s and not re.search(s['pattern'], v):
        out.append(f'{path}: {v!r} does not match {s["pattern"]}')
    if isinstance(v, dict):
        out += [f'{path}.{k}: missing' for k in s.get('required', []) if k not in v]
        props, extra = s.get('properties', {}), s.get('additionalProperties', True)
        for k, x in v.items():
            if k in props:
                out += errors(x, props[k], root, f'{path}.{k}')
            elif isinstance(extra, dict):
                out += errors(x, extra, root, f'{path}.{k}')
    if isinstance(v, list):
        if len(v) < s.get('minItems', 0):
            out.append(f'{path}: too few items')
        if 'items' in s:
            for i, x in enumerate(v):
                out += errors(x, s['items'], root, f'{path}[{i}]')
    return out


def doc_of(s, **kw):
    return op.build(None, snap=s, days=s.days, now=s.now, **kw)


# ---- R01 tool output --------------------------------------------------------------------------------------------

def test_r01_needs_recurrence_and_keeps_estimates_labelled():
    one = [result('a', 'mcp__docs__fetch', 200_000, T0, later=5)]
    assert op.r01_tool_output(snap(rows=long_session('a'), results=one)) == []  # one big result: not a pattern
    many = [result('a', 'mcp__docs__fetch', 120_000, T0 + i, later=5) for i in range(4)]
    (f,) = op.r01_tool_output(snap(rows=long_session('a'), results=many))
    assert f['rule'] == 'R01' and f['scope']['tool'] == 'mcp:docs'
    assert f['impact']['qualifier'] == 'upper_bound' and f['impact']['additive'] is False
    assert f['observation']['estimated_reread_tokens'] == 4 * 30_000 * 5
    assert any('chars/4' in x for x in f['limitations'])
    assert f['evidence_level'] == 'observed'  # size is observed; that it was unnecessary is never claimed


def test_r01_volume_needs_a_real_share_and_sizeable_results():
    rows = long_session('a', n=12)  # ~1.56M input tokens
    small = [result('a', 'terminal', 400, T0 + i, later=200) for i in range(400)]  # many small re-sent outputs: R03's domain
    assert op.r01_tool_output(snap(rows=rows, results=small)) == []
    mid = [result('a', 'execute_code', 8_000, T0 + i, later=10) for i in range(30)]  # 2K each, 600K exposure (~38%)
    (f,) = op.r01_tool_output(snap(rows=rows, results=small + mid))
    assert f['scope']['tool'] == 'execute_code' and 'share of re-sent context' in f['title']
    assert f['status'] == 'observation'  # upper-bound volume with no large result is not an 'investigate'
    assert f['observation']['mean_result_est_tokens'] == 2_000


def test_tool_shares_ignore_usage_from_agents_without_tool_data():
    # 600K of mid-size output in a 1.56M Hermes window is ~38% (a volume finding); adding 20M of Codex input, whose tool
    # results are never read, must not dilute that below the threshold or shrink the share it reports.
    rows = long_session('a', n=12)
    mid = [result('a', 'execute_code', 8_000, T0 + i, later=10) for i in range(30)]
    codex = long_session('c', n=150, profile='agent:codex')
    alone = op.r01_tool_output(snap(rows=rows, results=mid, source='all'))
    mixed = op.r01_tool_output(snap(rows=rows + codex, results=mid, source='all'))
    assert len(alone) == len(mixed) == 1
    assert mixed[0]['impact']['share_of_window_input'] == alone[0]['impact']['share_of_window_input']
    s = snap(rows=rows + codex, results=mid, source='all')
    assert s.tool_input_total == sum(r['input_tokens'] for r in rows) < s.input_total
    # under --source claude-code only agent:claude-code input is the base; under hermes, agent:claude-code is not
    cc = long_session('k', n=3, profile=op.profile.CLAUDE_AGENT)
    assert snap(rows=rows + cc, source='claude-code').tool_input_total == sum(r['input_tokens'] for r in cc)
    assert snap(rows=rows + cc, source='hermes').tool_input_total == sum(r['input_tokens'] for r in rows)
    # the denominator is published, and the document still matches the schema
    doc = doc_of(s)
    assert doc['coverage']['tool_result_input_tokens'] == s.tool_input_total
    assert errors(doc, SCHEMA) == []
    # each ingest adapter is reported under its own name; an unknown SDK agent stays 'sdk'
    oc, bot = long_session('o', n=2, profile='agent:opencode'), long_session('b', n=2, profile='agent:mybot')
    caps = doc_of(snap(rows=rows + codex + oc + bot, source='all'))['capabilities']
    assert sorted(caps) == ['codex', 'hermes', 'opencode', 'sdk'] and caps['codex']['tool_attribution'] == 'unavailable'


def test_r01_large_but_referenced_result_is_not_called_waste():
    rs = [result('a', 'read_file', 100_000, T0 + i, later=1, bounded=True) for i in range(3)]
    (f,) = op.r01_tool_output(snap(rows=long_session('a'), results=rs))
    assert f['impact']['qualifier'] == 'estimate' and f['observation']['unreferenced_large_results_heuristic'] == 0
    assert 'waste' not in f['title'].lower() and any('necessary' in x for x in f['limitations'])


# ---- R02 repeated reads -----------------------------------------------------------------------------------------

def test_r02_distinct_slices_changed_files_and_compactions_are_excluded():
    rs = []
    for i in range(12):  # same file, different sizes: different slices or edited in between
        rs.append(result('a', 'read_file', 1_000 + i, T0 + i, path='src/x.py'))
    for i in range(12):  # compaction boundary after each read: a legitimate re-read
        rs.append(result('b', 'read_file', 5_000, T0 + i, path='src/y.py', bounded=True))
    assert op.r02_repeated_reads(snap(rows=long_session('a'), results=rs)) == []


def test_r02_identical_repeats_are_a_potential_inefficiency_only():
    rs = [result('a', 'read_file', 8_000, T0 + i, path='C:/Users/ben/secret/x.py') for i in range(12)]
    (f,) = op.r02_repeated_reads(snap(rows=long_session('a'), results=rs))
    assert f['evidence_level'] == 'inferred' and f['observation']['identical_size_repeats'] == 11
    assert f['observation']['worst_file'] == 'x.py'  # a file name, never the path
    assert 'Users' not in json.dumps(f) and 'Potential inefficiency, not confirmed waste' in f['limitations']


# ---- R03 context growth -----------------------------------------------------------------------------------------

def test_r03_large_stable_cached_session_no_longer_fires_on_token_count():
    assert op.r03_context_growth(snap(rows=long_session('a', n=12))) == []  # 130K, 99% cached: not a finding


def test_r03_short_spikes_or_small_sessions_are_normal_workload():
    rows = long_session('a', n=5) + [row('b', i, T0 + i * 30, 20_000 + i * 1_000) for i in range(50)]
    assert op.r03_context_growth(snap(rows=rows)) == []


# ---- R04 cache rebuilds -----------------------------------------------------------------------------------------

def rebuild_session(sid, n, gap, start=T0, model_switch=False):
    rows, t = [], start
    for i in range(n + 1):
        model = 'other' if model_switch and i % 2 else 'm'
        rows.append(row(sid, i, t, 60_000, read=0, write=60_000, model=model))
        t += 5 + gap
    return rows


def test_r04_separates_idle_association_from_unexplained_and_never_asserts_cause():
    s = snap(rows=rebuild_session('a', 12, gap=900) + rebuild_session('b', 12, gap=10, start=T0 + 50_000))
    fs = {f['scope']['association']: f for f in op.r04_cache_rebuilds(s)}
    assert set(fs) == {'idle', 'unexplained'}
    assert fs['idle']['evidence_level'] == 'observed' and fs['unexplained']['evidence_level'] == 'inferred'
    assert any('association' in x for x in fs['idle']['limitations'])
    assert fs['idle']['observation']['all_rebuilds_by_association']['idle']['rebuilds'] == 12


def test_r04_small_shrink_with_a_broken_prefix_is_a_context_rewrite():
    rows = []
    for i in range(14):  # 14 sessions: a 150K call, then 135K with only the 20K system prefix still cached
        rows.append(row(f's{i}', 0, T0 + i * 100, 150_000, read=149_000, write=1_000))
        rows.append(row(f's{i}', 1, T0 + i * 100 + 20, 135_000, read=20_000, write=115_000))
    (f,) = op.r04_cache_rebuilds(snap(rows=rows))
    assert f['scope']['association'] == 'context_rewrite' and f['evidence_level'] == 'inferred'
    assert any('not recorded' in x for x in f['limitations'])


def test_r04_large_append_reading_the_whole_prefix_is_not_a_rebuild():
    rows, t = [], T0
    for i in range(15):  # each call reads the previous prompt from cache and appends a big tool result
        prev = 20_000 + i * 50_000
        rows.append(row('a', i, t, prev + 50_000, read=prev, write=50_000 + 1))
        t += 10
    assert op.r04_cache_rebuilds(snap(rows=rows)) == []


def test_r04_normal_cache_growth_is_quiet():
    rows = [row('a', i, T0 + i * 10, 10_000 + i * 500, read=10_000 + (i - 1) * 500, write=500) for i in range(40)]
    assert op.r04_cache_rebuilds(snap(rows=rows)) == []


# ---- R05 model allocation (the old summary fallback) --------------------------------------------------------------

def test_r05_dominant_model_without_outcomes_never_recommends_a_switch():
    (f,) = op.r05_model_allocation(snap(rows=long_session('a', model='opus')))
    assert f['status'] == 'collect_evidence' and f['evidence_level'] == 'insufficient_evidence'
    assert f['recommendation']['action'].startswith('Do not change routing')
    assert 'cheaper' not in f['title'].lower()


def test_summary_fallback_no_longer_says_route_to_a_cheaper_model():
    from tokenscope import summary
    line = summary.first_action({'waste': [], 'by_model': [('opus', 80)]})
    assert 'route routine work' not in line and 'does not justify a model change' in line


def tasks_for(sids, passed, start=T0):
    return [outcomes._task(f't-{sid}', p, sid=sid) for sid, p in zip(sids, passed)]


def test_r05_cheaper_model_that_fails_more_is_not_recommended():
    rows, sids, ok = [], [], []
    for i in range(40):  # opus: 40 tasks all passing; haiku: 40 tasks mostly failing
        for model, sid, p in (('opus', f'o{i}', True), ('haiku', f'h{i}', i % 4 == 0)):
            rows.append(row(sid, 0, T0 + i * 100 + (model == 'haiku'), 50_000, model=model))
            sids.append(sid)
            ok.append(p)
    rows += [row(f'o{i}', 1, T0 + i * 100 + 2, 50_000, model='opus') for i in range(40)]  # opus dominates usage
    (f,) = op.r05_model_allocation(snap(rows=rows, tasks=tasks_for(sids, ok), mult={'opus': 5.0}))
    assert f['status'] in ('observation', 'experiment') and f['evidence_level'] in ('insufficient_evidence', 'simulated')
    assert not f['recommendation']['action'].lower().startswith('switch')


# ---- R06/R07/R08/R09/R10 ------------------------------------------------------------------------------------------

def test_r06_delegation_is_observed_overhead_not_proven_waste():
    meta = {f'k{i}': dict(model='m', cwd=None, root=None, parent='hub') for i in range(6)}
    rows = long_session('hub', n=3) + [r for i in range(6) for r in long_session(f'k{i}', n=3)]
    (f,) = op.r06_delegation(snap(rows=rows, meta=meta))
    assert f['status'] == 'observation' and any('duplicate work' in x for x in f['limitations'])
    assert any('quality' in t for t in f['recommendation']['tradeoffs'])


def test_r07_failure_accounting_is_marked_incomplete():
    failed = [dict(row('a', 100 + i, T0 + i, 0, known=False), outcome='error', error_type='rate_limit') for i in range(12)]
    (f,) = op.r07_failures(snap(rows=long_session('a', n=40), failed=failed))
    assert f['observation']['failed_calls'] == 12 and f['observation']['top_error_types'][0]['type'] == 'rate_limit'
    assert any('invisible' in x for x in f['limitations'])
    assert op.r07_failures(snap(rows=long_session('a', n=40), failed=failed[:3])) == []


def test_r08_without_history_says_nothing():
    assert op.r08_anomalies(snap(rows=long_session('a'))) == []


def test_r09_only_with_user_limits_and_never_claims_provider_limits():
    rows = long_session('a', n=12)
    assert op.r09_budgets(snap(rows=rows)) == []
    s = snap(rows=[dict(r, started_at=NOW - 600 + i, ended_at=NOW - 599 + i, provider='p') for i, r in enumerate(rows)],
             route_limits={'p': {'5h': 100}})
    fs = op.r09_budgets(s)
    assert fs and any('not visible' in x for x in fs[0]['limitations'])


def test_r10_abstains_below_min_tasks_and_names_the_next_step():
    (f,) = op.r10_quality(snap(rows=long_session('a'), tasks=tasks_for(['a'], [True])))
    assert f['evidence_level'] == 'insufficient_evidence' and 'tokenscope outcome run' in json.dumps(f['verification'])


def test_r12_only_completed_experiments_are_verified():
    rep = dict(status='complete', baseline='full', margin=0.05, recommendations={'coding': {'arm': 'compress-50'}},
               comparisons=[], caveats=['small suite'])
    (f,) = op.r12_compression(snap(experiments=[('e1', rep), ('e2', dict(rep, status='incomplete')), ('e3', None)]))
    assert f['evidence_level'] == 'experimentally_verified' and f['status'] == 'verified'


# ---- engine: ranking, overlaps, abstention, determinism, contract --------------------------------------------------

def busy_snapshot():
    uncached = [row('a', i, T0 + 30 * i, 130_000 + i) for i in range(15)]  # R03: unknown capacity, re-sent uncached
    rows = uncached + rebuild_session('b', 12, gap=900, start=T0 + 40_000)
    rs = [result('a', 'mcp__docs__fetch', 120_000, T0 + i, later=5) for i in range(4)]
    rs += [result('a', 'read_file', 8_000, T0 + 100 + i, path='x.py') for i in range(12)]
    return snap(rows=rows, results=rs)


def test_ranking_is_deterministic_tiered_and_findings_are_not_summed():
    a, b = doc_of(busy_snapshot()), doc_of(busy_snapshot())
    assert a['findings'] == b['findings'] and a['findings']
    keys = [op.rank_key(dict(f, _sessions=[])) for f in a['findings']]
    assert [k[0] for k in keys] == sorted(k[0] for k in keys)  # evidence strength leads
    assert [f['priority'] for f in a['findings']] == list(range(1, len(a['findings']) + 1))
    assert all(f['impact']['additive'] is False for f in a['findings'])
    assert 'total_savings' not in json.dumps(a)
    shared = {f['rule']: f['overlaps_with'] for f in a['findings']}
    assert any(x.startswith('R03') for x in shared['R01']) and any(x.startswith('R01') for x in shared['R03'])


def test_populated_output_validates_against_the_published_schema():
    d = doc_of(busy_snapshot())
    assert errors(d, SCHEMA) == [] and d['conclusion'] == 'recommendations'


def test_empty_and_quiet_windows_are_distinguished_and_valid():
    empty = doc_of(snap())
    assert empty['conclusion'] == 'no_data' and errors(empty, SCHEMA) == []
    assert 'No calls recorded' in op.render(empty)
    quiet = doc_of(snap(rows=[row('a', i, T0 + i * 60, 5_000, read=4_000, write=100) for i in range(30)]))
    assert quiet['conclusion'] in ('no_supported_recommendation', 'observations_only') and errors(quiet, SCHEMA) == []
    text = op.render(quiet)
    assert 'No sufficiently supported' in text or 'No change is recommended yet' in text


def test_all_unknown_usage_is_unknown_not_zero():
    d = doc_of(snap(rows=[row('a', i, T0 + i, 0, known=False) for i in range(20)]))
    assert d['coverage']['unknown_usage_calls'] == 20 and d['observed']['cache_read_share_of_input'] is None
    assert errors(d, SCHEMA) == []


def test_retention_limited_window_is_reported():
    s = snap(rows=long_session('a', start=NOW - 2 * 86400), days=30, start=NOW - 2 * 86400 - 60)
    c = op.coverage(s)
    assert c['retention_limited'] and c['covered_days'] < 3 and c['requested_days'] == 30


def test_a_broken_rule_is_reported_not_fatal():
    def boom(s):
        raise RuntimeError('x')
    d = op.build(None, snap=busy_snapshot(), rules=(boom, op.r03_context_growth))
    assert d['rule_errors'] == [{'rule': 'BOOM', 'error': 'RuntimeError'}] and d['findings']


def test_non_finite_numbers_are_rejected():
    def nan_rule(s):
        f = op.r03_context_growth(s)[0]
        f['impact']['value'] = float('nan')
        return [f]
    with pytest.raises(ValueError, match='non-finite'):
        op.build(None, snap=busy_snapshot(), rules=(nan_rule,))


def test_explain_by_id_or_unique_rule():
    d = doc_of(busy_snapshot())
    f = d['findings'][0]
    assert op.explain(d, f['id']) is f and op.explain(d, 'nope') is None
    full = '\n'.join(op.render_finding(f, full=True))
    assert 'Limitations:' in full and 'Verify:' in full


# ---- review fixes: privacy, determinism, bounds ---------------------------------------------------------------------

def test_r02_windows_paths_reduce_to_a_base_name_and_ties_are_deterministic():
    rs = []
    for path in ('C:\\Users\\ben\\secret\\a.py', 'C:\\Users\\ben\\secret\\b.py'):  # tie: 6 identical reads each
        rs += [result('a', 'read_file', 8_000, T0 + i, path=path) for i in range(6)]
    names = {op.r02_repeated_reads(snap(rows=long_session('a'), results=rs))[0]['observation']['worst_file'] for _ in range(5)}
    assert names == {'a.py'}
    code = ('import json,sys;sys.path.insert(0,"tests");from test_optimise import *;'
            'rs=[result("a","read_file",8000,T0+i,path=p) for p in ("x/b.py","x/a.py") for i in range(6)];'
            'print(op.r02_repeated_reads(snap(rows=long_session("a"),results=rs))[0]["observation"]["worst_file"])')
    seen = {subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True,
                           env={**__import__('os').environ, 'PYTHONHASHSEED': str(seed)}).stdout.strip() for seed in (1, 2, 3)}
    assert seen == {'a.py'}


def test_outcome_store_error_text_is_not_exposed(tmp_path, monkeypatch):
    from test_v2 import make_home
    home = make_home(tmp_path)
    monkeypatch.setattr(outcomes, 'load_store', lambda *a, **k: (_ for _ in ()).throw(OSError(f'{home}/outcomes.jsonl secret')))
    d = op.build(home, days=7)
    assert d['coverage']['outcomes']['note'] == 'outcome store unreadable (OSError)' and 'secret' not in json.dumps(d)


def test_r12_names_and_caveats_are_sanitised():
    rep = dict(status='complete', baseline='full', margin=0.05, recommendations={'t': {'arm': 'a'}}, comparisons=[],
               caveats=['\x1b[2Jboom'])
    (ok,) = op.r12_compression(snap(experiments=[('exp-1', rep)]))
    assert ok['verification']['commands'] == ['tokenscope compress-experiment report exp-1']
    assert '\x1b' not in json.dumps(ok['limitations'], ensure_ascii=False)
    (bad,) = op.r12_compression(snap(experiments=[('x; rm -rf ~ \x1b[2J', rep)]))
    assert bad['verification']['commands'] == [] and '\x1b' not in bad['title']


def test_days_are_bounded():
    assert op.Snapshot.of(days=10_000, now=NOW).days == op.MAX_DAYS
    for bad in (0, -1, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            op.Snapshot.of(days=bad, now=NOW)


def test_dashboard_route_clamps_days(tmp_path, monkeypatch):
    import importlib.util
    import types
    from test_dashboard_support import DASHBOARD
    from test_v2 import make_home
    home = make_home(tmp_path)
    hc = types.ModuleType('hermes_constants')
    hc.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, 'hermes_constants', hc)
    spec = importlib.util.spec_from_file_location('ts_plugin_api_days', DASHBOARD / 'plugin_api.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.get_optimise(days=10**9)['days'] == 90 and mod.get_optimise(days=-5)['days'] == 1


def test_no_network_is_opened(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **k: pytest.fail('optimise must not open a connection'))
    monkeypatch.setattr(socket, 'create_connection', lambda *a, **k: pytest.fail('optimise must not open a connection'))
    assert doc_of(busy_snapshot())['findings']


def test_r08_relies_on_central_semantics_and_counts_new_activity(monkeypatch):
    from tokenscope import anomalies
    alerts = [dict(scope='session', key='k', metric='weighted_units', value=90000, baseline_median=0, score=None, state='new_activity'),
              dict(scope='session', key='k2', metric='weighted_units', value=9, baseline_median=1.0, score=9.0, state='unexpected_deviation')]
    monkeypatch.setattr(anomalies, 'report', lambda *a, **k: dict(alerts=alerts))
    (f,) = op.r08_anomalies(snap(rows=long_session('a')))
    assert f['observation']['session_alerts'] == 2 and f['observation']['new_activity_alerts'] == 1
    monkeypatch.setattr(anomalies, 'report', lambda *a, **k: dict(alerts=[]))
    assert op.r08_anomalies(snap(rows=long_session('a'))) == []


def test_upper_bound_sizes_rank_after_measured_ones_in_a_tier():
    d = doc_of(busy_snapshot())
    for lvl in op.LEVELS:
        q = [op.BASIS.index(f['impact']['qualifier']) for f in d['findings'] if f['evidence_level'] == lvl]
        assert q == sorted(q)  # within one evidence level: observed, then estimates, then upper bounds


def test_r07_failed_tasks_branch():
    sids = [f'f{i}' for i in range(6)]
    rows = [r for sid in sids for r in long_session(sid, n=2)]
    (f,) = op.r07_failures(snap(rows=rows, tasks=tasks_for(sids, [False] * 6)))
    assert f['rule'] == 'R07'


# ---- security: untrusted names --------------------------------------------------------------------------------------

def test_terminal_escapes_bidi_and_long_names_are_neutralised():
    evil = 'mcp__\x1b]8;;http://x\x07pwn\x1b[2J\u202e__fetch'
    rs = [result('a', evil, 120_000, T0 + i) for i in range(4)]
    d = doc_of(snap(rows=long_session('a'), results=rs))
    text = op.render(d, show_all=True) + '\n'.join(op.render_finding(d['findings'][0], full=True))
    assert '\x1b' not in text and '\u202e' not in text and '\x07' not in text
    assert '\x1b' not in json.dumps(d, ensure_ascii=False)


def test_commands_are_fixed_strings_and_nothing_executes(monkeypatch):
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('optimise must not run commands'))
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('optimise must not run commands'))
    rs = [result('a', 'tool; rm -rf ~', 120_000, T0 + i) for i in range(4)]
    d = doc_of(snap(rows=long_session('a'), results=rs))
    for f in d['findings']:
        for c in f['inspect'] + f['verification'].get('commands', []):
            assert c.startswith('tokenscope ') and 'rm -rf' not in c
        assert f['verification']['automatic'] is False


def test_html_report_escapes_finding_text(tmp_path, monkeypatch):
    from tokenscope import report
    s = snap(rows=long_session('a'), results=[result('a', '<img src=x onerror=alert(1)>', 120_000, T0 + i) for i in range(4)])
    orig = op.build
    monkeypatch.setattr(op, 'build', lambda *a, **k: orig(None, snap=s))
    html = report._recommendations(tmp_path, None, 7, NOW, None)
    assert '<img' not in html and '&lt;img' in html and 'tokenscope optimise --explain R' in html


# ---- CLI, ledger integration, dashboard -----------------------------------------------------------------------------

def cli(home, *args, encoding='utf-8'):
    env = {**os.environ, 'PYTHONIOENCODING': encoding}  # Windows CI consoles default to cp1252
    return subprocess.run([sys.executable, '-m', 'tokenscope', *args, '--home', str(home)], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120, encoding=encoding)


def test_cli_both_spellings_json_and_no_writes(tmp_path):
    from test_dashboard_support import snapshot
    from test_v2 import make_home
    home = make_home(tmp_path)
    data = lambda: [x for x in snapshot(home) if not x[0].endswith(('-shm', '-wal'))]  # noqa: E731 - SQLite WAL readers add these
    before = data()
    a, b = cli(home, 'optimise', '--json'), cli(home, 'optimize', '--json')
    assert a.returncode == 0 and b.returncode == 0, a.stderr
    da, db = json.loads(a.stdout), json.loads(b.stdout)
    assert da['schema'] == 'tokenscope.recommendations.v1' and errors(da, SCHEMA) == []
    timeless = lambda d: {k: v for k, v in d.items() if k not in ('generated_at', 'coverage')}  # noqa: E731 - runs differ by a second
    assert timeless(da) == timeless(db) and da['coverage']['calls'] == db['coverage']['calls']
    assert data() == before  # read-only: no ledger, outcome or config file changes (same check as every report command)
    text = cli(home, 'optimise')
    assert text.returncode == 0 and 'TOKENSCOPE / OPTIMISE' in text.stdout and 'not billing' in text.stdout
    bad = cli(home, 'optimise', '--explain', 'R99')
    assert bad.returncode == 2 and 'no single finding' in bad.stdout


def test_cli_survives_a_legacy_code_page(tmp_path, monkeypatch):
    rs = [result('a', 'mcp__文档__fetch→', 120_000, T0 + i) for i in range(4)]
    s = snap(rows=long_session('a'), results=rs)
    orig = op.build
    monkeypatch.setattr(op, 'build', lambda *a, **k: orig(None, snap=s))
    import argparse
    import io
    buf = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
    monkeypatch.setattr(sys, 'stdout', buf)
    args = argparse.Namespace(home=str(tmp_path), source='hermes', profile=None, days=7, claude_dir=None, multipliers=None,
                              explain=None, json=False, top=5, all=True)
    assert op.run(args) == 0
    buf.flush()
    assert b'TOKENSCOPE / OPTIMISE' in buf.buffer.getvalue()


def test_cli_missing_ledger_is_no_data(tmp_path):
    r = cli(tmp_path / 'nothing', 'optimise', '--json')
    assert r.returncode == 0 and json.loads(r.stdout)['conclusion'] == 'no_data'


def test_dashboard_route_shares_the_backend_contract(tmp_path, monkeypatch):
    import importlib.util
    import types
    from test_dashboard_support import DASHBOARD
    from test_v2 import make_home
    home = make_home(tmp_path)
    hc = types.ModuleType('hermes_constants')
    hc.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, 'hermes_constants', hc)
    spec = importlib.util.spec_from_file_location('ts_plugin_api_opt', DASHBOARD / 'plugin_api.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    r = mod.get_optimise()
    assert r['status'] == 'ok' and r['schema'] == 'tokenscope.recommendations.v1' and r['label'] == 'proxy, not billing'
    assert len(r['findings']) <= 5 and r['conclusion'] in ('recommendations', 'observations_only', 'no_supported_recommendation')
    assert 'C:\\' not in json.dumps(r) and '/optimise' in {x.path for x in mod.router.routes}
    assert mod.get_optimise(profile='../../etc')['status'] == 'error'


def test_ui_surfaces_render_server_text_only():
    for f in (ROOT / 'dashboard' / 'dist' / 'index.js', ROOT / 'desktop' / 'plugin.js'):
        src = f.read_text(encoding='utf-8')
        assert 'useApi("optimise?days="' in src and 'function Optimise' in src
        assert 'dangerouslySetInnerHTML' not in src and 'innerHTML' not in src


@pytest.mark.parametrize('n', [20_000])
def test_bounded_runtime_on_a_large_synthetic_window(n):
    rows = []
    for s in range(n // 50):
        rows += long_session(f's{s}', n=50, start=T0 + s * 10)
    rs = [result(f's{i % 400}', 'read_file', 4_000 + i % 7, T0 + i, path=f'f{i % 50}.py') for i in range(20_000)]
    t = time.perf_counter()
    d = doc_of(snap(rows=rows, results=rs))
    assert time.perf_counter() - t < 20 and errors(d, SCHEMA) == []


# ---- follow-ups: window and boundary fixes ---------------------------------------------------------------------

def test_r09_week_window_is_not_cut_by_a_short_days_window():
    rows = [dict(r, provider='p') for r in (row('a', 0, NOW - 3600, 0, out=1000), row('a', 1, NOW - 3 * 86400, 0, out=1000))]
    full = op.attrib.windows_report(rows, NOW)['routes']['p']['week']['used']
    limits = {'p': {'week': full / 0.9}}  # both calls together are 90% of the week budget, one alone 45%
    for days in (1, 3, 7):
        (f,) = op.r09_budgets(snap(rows=rows, days=days, route_limits=limits))
        (w,) = [w for w in f['observation']['windows'] if w['window'] == 'week']
        assert w['used'] == full, days


def test_days_inf_is_a_cli_error_not_a_traceback(capsys):
    from tokenscope.cli import _positive, main
    for text in ('inf', '1e999', 'nan'):
        with pytest.raises(argparse.ArgumentTypeError):
            _positive(text)
    for cmd in ('optimise', 'windows', 'profile'):
        with pytest.raises(SystemExit) as e:
            main([cmd, '--days', 'inf'])
        assert e.value.code == 2
    assert 'must be a finite number' in capsys.readouterr().err


def outcome_home(tmp_path, recorded):
    from test_v2 import make_home
    home = make_home(tmp_path)
    p = outcomes.store_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(''.join(json.dumps(dict(id=k, passed=True, recorded_at=v)) + '\n' for k, v in recorded.items()), encoding='utf-8')
    return home


def test_outcome_store_uses_the_snapshot_clock_and_bounded_days(tmp_path):
    now = 1_000_000_000  # far in the past: wall-clock time.time() can never be near it, so reverting the fix fails
    home = outcome_home(tmp_path, {'recent': now - 3600, 'old': now - 400 * 86400})
    s = op.Snapshot(home, days=10_000, now=now)  # days bound to 366
    assert [t['id'] for t in s.tasks] == ['recent']


class _Gone:
    stem = name = 'gone'

    def stat(self):
        raise FileNotFoundError('deleted mid-run')


def test_experiments_in_progress_do_not_hide_an_older_verified_one(tmp_path, monkeypatch):
    from tokenscope import compressexp
    d = compressexp.exp_dir(tmp_path)
    d.mkdir(parents=True)
    for i in range(8):  # e0 is the oldest and the only complete one
        (d / f'e{i}.json').write_text('{}')
        os.utime(d / f'e{i}.json', (NOW - 1000 + i * 10,) * 2)
    monkeypatch.setattr(compressexp, 'report', lambda home, name, resamples: dict(status='complete' if name == 'e0' else 'incomplete'))
    assert 'e0' in [n for n, rep in op._experiments(tmp_path) if rep['status'] == 'complete']


def test_experiment_deleted_mid_run_is_skipped(tmp_path, monkeypatch):
    from tokenscope import compressexp
    d = compressexp.exp_dir(tmp_path)
    d.mkdir(parents=True)
    (d / 'ok.json').write_text('{}')
    real = Path.glob
    monkeypatch.setattr(Path, 'glob', lambda self, pat: [*real(self, pat), _Gone()] if self == d else real(self, pat))
    monkeypatch.setattr(compressexp, 'report', lambda home, name, resamples: dict(status='complete'))
    assert [n for n, _ in op._experiments(tmp_path)] == ['ok']


def test_incomplete_experiments_count_toward_total_read_limit(tmp_path, monkeypatch):
    from tokenscope import compressexp
    d = compressexp.exp_dir(tmp_path)
    d.mkdir(parents=True)
    for i in range(op.MAX_EXPERIMENT_READS + 3):
        path = d / f'e{i}.json'
        path.write_text('{}')
        os.utime(path, (NOW - 1000 + i,) * 2)
    monkeypatch.setattr(compressexp, 'report', lambda *args, **kwargs: dict(status='incomplete'))
    assert [name for name, _ in op._experiments(tmp_path)] == [
        f'e{i}' for i in range(op.MAX_EXPERIMENT_READS + 2, 2, -1)
    ]


def test_r04_rebuild_after_a_zero_input_call_is_not_a_large_append():
    rows = []
    for i in range(12):
        t = T0 + i * 10_000
        rows.append(row(f's{i}', 0, t, 0, out=10))
        rows.append(row(f's{i}', 1, t + 900, 60_000, read=0, write=60_000))
    (f,) = op.r04_cache_rebuilds(snap(rows=rows))
    assert f['scope']['association'] == 'idle' and f['observation']['rebuilds'] == 12


# ---- grouping, ranking and actionability (labelled fixtures, defined before the assertions) -----------------------
# Each fixture states the truth it encodes: which findings are one problem, and why.

def fx(rule, name, sessions=(), *, status='investigate', level='observed', qualifier='observed', value=1_000, share=0.05,
       association=None, mech=(), action='Narrow the output of this tool with offsets and result limits.'):
    scope = dict(source='hermes', **({'association': association} if association else {}))
    return op.finding(rule, name, category='tool_output', title=f'{rule} {name}', status=status, level=level, scope=scope,
                      observation=dict(n=1), impact=dict(metric='m', value=value, qualifier=qualifier, share_of_window_input=share,
                                                         basis='fixture'),
                      action=action, reason='fixture reason', tradeoffs=['fixture risk'], verification=dict(method='m', automatic=False),
                      limitations=[], inspect=['tokenscope x'], sessions=sessions, mech=mech)


def groups_of(*fs, **kw):
    return op.build(None, snap=snap(rows=long_session('a', n=3)), days=7, now=NOW, rules=[lambda s: list(fs)], **kw)


def by_id(d):
    return {f['id']: f for f in d['findings']}


def test_complete_overlap_declared_pair_is_likely_associated_never_confirmed():
    S = [f's{i}' for i in range(4)]
    d = groups_of(fx('R01', 'tool', S), fx('R02', 'reads', S))  # same sessions; R01/R02 declared associated, not confirmable
    (g,) = d['groups']
    (m,) = g['members']
    assert m['relation'] == 'likely_associated' and g['mechanism_status'] == 'hypothesis' and m['shared_sessions'] == 4
    assert g['additive'] is False and len(g['findings']) == 2 and len(d['findings']) == 2  # findings[] kept


def test_complete_overlap_without_a_declared_relation_is_only_a_shared_observation():
    S = ['s1', 's2', 's3']
    d = groups_of(fx('R06', 'deleg', S), fx('R08', 'anom', S))
    (g,) = d['groups']
    assert g['members'][0]['relation'] == 'shared_observation' and g['mechanism_status'] == 'unidentified'
    assert any('coincidence' in x for x in g['alternative_explanations'])


def test_partial_overlap_below_half_stays_separate():
    d = groups_of(fx('R01', 'a', ['s1', 's2', 's3', 's4']), fx('R02', 'b', ['s4', 's5', 's6', 's7']))  # 1 of 4 shared
    assert len(d['groups']) == 2 and all(f['group_relation'] == 'independent' for f in d['findings'])
    assert all(f['overlaps_with'] == [] for f in d['findings'])


def test_independent_problems_in_one_profile_are_not_merged():
    d = groups_of(fx('R01', 'a', ['s1', 's2', 's3']), fx('R04', 'idle', ['s7', 's8', 's9'], association='idle'))
    assert len(d['groups']) == 2  # same profile, different sessions: no shared evidence


def test_common_symptom_with_different_causes_is_not_one_mechanism():
    S = [f's{i}' for i in range(5)]  # both are cache rebuilds in the same sessions, but idle gaps and rewrites differ
    d = groups_of(fx('R04', 'idle', S, association='idle'), fx('R04', 'rw', S, association='context_rewrite', level='inferred'))
    (g,) = d['groups']
    assert g['members'][0]['relation'] == 'shared_observation' and 'confirmed' not in g['mechanism_status']
    assert not any(m['relation'] == 'confirmed_common_mechanism' for m in g['members'])


def test_confirmed_needs_declared_pair_and_supporting_data():
    S = [f's{i}' for i in range(4)]
    ok = groups_of(fx('R03', 'ctx', S, mech=S), fx('R04', 'rw', S, association='context_rewrite', level='inferred'))
    (g,) = ok['groups']
    assert g['members'][0]['relation'] == 'confirmed_common_mechanism' and g['mechanism_status'] == 'confirmed'
    assert g['evidence_level'] == 'inferred'  # never stronger than the weakest primary evidence (R04 is inferred)
    weak = groups_of(fx('R03', 'ctx', S, mech=[]), fx('R04', 'rw', S, association='context_rewrite', level='inferred'))
    assert weak['groups'][0]['members'][0]['relation'] == 'likely_associated'  # declared but no trigger data: not confirmed


def test_real_rows_long_rewriting_sessions_confirm_one_mechanism():
    def rewriting(sid, start, n=16):
        rows, prev = [], 0
        for i in range(n):
            p = 20_000 + 6_000 * i if i % 2 == 0 else int(prev * 0.95)  # grows, then pruning shrinks it and breaks the prefix
            rows.append(row(sid, i, start + 30 * i, p, read=2_000, write=p - 2_000))
            prev = p
        return rows
    d = doc_of(snap(rows=sum((rewriting(f's{k}', T0 + k * 10_000) for k in range(3)), [])))
    g = next(g for g in d['groups'] if any(m['relation'] == 'confirmed_common_mechanism' for m in g['members']))
    assert by_id(d)[g['primary']]['rule'] == 'R03' and g['mechanism_status'] == 'confirmed'
    assert errors(d, SCHEMA) == []


def test_insufficient_evidence_names_no_mechanism():
    d = groups_of(fx('R04', 'unexplained', ['s1', 's2'], association='unexplained', level='inferred'),
                  fx('R05', 'model', status='collect_evidence', level='insufficient_evidence', qualifier='observed'))
    assert {g['mechanism_status'] for g in d['groups']} == {'unidentified'}
    assert all(g['possible_mechanism'].startswith('Not ') for g in d['groups'] if g['evidence_level'] == 'insufficient_evidence')


def test_huge_upper_bound_never_outranks_a_smaller_observed_problem():
    big = fx('R01', 'big', ['s1'], qualifier='upper_bound', value=100_000_000, share=0.9, level='observed')
    small = fx('R04', 'small', ['s2'], association='idle', qualifier='observed', value=5_000, share=0.001, status='observation')
    d = groups_of(big, small)
    assert [f['rule'] for f in d['findings']] == ['R04', 'R01'] and d['groups'][0]['primary'] == small['id']
    # lower evidence loses to higher evidence whatever its size
    weak = fx('R02', 'weak', ['s3'], level='inferred', qualifier='observed', value=10**9, share=0.99)
    assert op.rank_key(small) < op.rank_key(weak)


def test_rank_key_is_lexicographic_not_a_score():
    a = fx('R01', 'a', ['s1', 's2'], share=0.01)
    b = fx('R01', 'b', ['s1'], share=0.9)
    assert op.rank_key(a) < op.rank_key(b)  # more affected sessions before a larger share
    assert op.rank_key(fx('R02', 'c', ['s1'], share=0.5)) < op.rank_key(fx('R03', 'c', ['s1'], share=0.5))  # rule/id last, stable


def test_output_is_deterministic_and_independent_of_rule_order():
    a = doc_of(busy_snapshot())
    b = doc_of(busy_snapshot())
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    s = busy_snapshot()
    rev = op.build(None, snap=s, days=s.days, now=s.now, rules=list(reversed(op.RULES)))
    assert [g['id'] for g in rev['groups']] == [g['id'] for g in a['groups']]
    assert [f['id'] for f in rev['findings']] == [f['id'] for f in a['findings']]


def test_healthy_install_has_no_problems():
    rows = [row('a', i, T0 + i * 60, 5_000, read=4_000, write=100) for i in range(30)] + long_session('b', n=12)  # cached, stable
    d = doc_of(snap(rows=rows))
    # the only thing a healthy window may carry is the standing request to record outcomes (R05/R10 evidence collection)
    assert {f['kind'] for f in d['findings']} <= {'evidence_collection'} and d['conclusion'] == 'observations_only'
    assert not [f for f in d['findings'] if f['rule'] in ('R01', 'R02', 'R03', 'R04', 'R06', 'R07', 'R08', 'R09')]
    nothing = op.build(None, snap=snap(rows=rows), days=7, now=NOW, rules=[op.r03_context_growth, op.r04_cache_rebuilds])
    assert nothing['findings'] == [] and nothing['groups'] == [] and nothing['conclusion'] == 'no_supported_recommendation'
    assert errors(nothing, SCHEMA) == []


def test_kind_maps_from_status_and_status_is_kept():
    d = doc_of(busy_snapshot())
    assert all(f['kind'] == op.KIND_OF[f['status']] and f['kind'] in op.KINDS for f in d['findings'])
    assert set(op.KIND_OF) == set(op.TIERS)


def test_group_never_sums_and_references_known_findings():
    d = doc_of(busy_snapshot())
    ids = {f['id'] for f in d['findings']}
    assert sorted(i for g in d['groups'] for i in g['findings']) == sorted(ids)  # each finding in exactly one group
    assert all(g['additive'] is False and g['primary'] in ids and g['evidence_level'] in op.LEVELS for g in d['groups'])
    assert errors(d, SCHEMA) == []


def _every_rule_findings(monkeypatch):
    from tokenscope import anomalies
    monkeypatch.setattr(anomalies, 'report', lambda *a, **k: dict(alerts=[dict(scope='session', key='k', metric='m', value=1, baseline_median=1.0,
                                                                              score=9.0, state='unexpected_deviation')]))
    fs = list(doc_of(busy_snapshot())['findings'])
    meta = {f'k{i}': dict(model='m', cwd=None, root=None, parent='hub') for i in range(6)}
    rows = long_session('hub', n=3) + [r for i in range(6) for r in long_session(f'k{i}', n=3)]
    failed = [dict(row('a', 100 + i, T0 + i, 0, known=False), outcome='error', error_type='rate_limit') for i in range(12)]
    fs += op.r06_delegation(snap(rows=rows, meta=meta)) + op.r07_failures(snap(rows=long_session('a', n=40), failed=failed))
    fs += op.r05_model_allocation(snap(rows=long_session('a'))) + op.r10_quality(snap(rows=long_session('a')))
    fs += op.r08_anomalies(snap(rows=long_session('a')))
    fs += op.r09_budgets(snap(rows=[dict(r, started_at=NOW - 600 + i, ended_at=NOW - 599 + i, provider='p')
                                    for i, r in enumerate(long_session('a'))], route_limits={'p': {'5h': 100}}))
    rep = dict(status='complete', baseline='full', margin=0.05, recommendations={'coding': {'arm': 'c'}}, comparisons=[], caveats=[])
    fs += op.r12_compression(snap(experiments=[('e1', rep)]))
    return fs


def test_every_rule_answers_the_seven_questions(monkeypatch):
    fs = _every_rule_findings(monkeypatch)
    assert {f['rule'] for f in fs} >= {'R01', 'R02', 'R03', 'R04', 'R05', 'R06', 'R07', 'R08', 'R09', 'R10', 'R12'}
    for f in fs:
        r = f['recommendation']
        for name, v in (('observed', f['observation']), ('why it matters', r['reason']), ('evidence', f['evidence_level']),
                        ('possible cause', f['possible_cause']), ('what to change', r['action']), ('risks', r['tradeoffs']),
                        ('how to verify', f['verification'])):
            assert v, (f['id'], name)
        assert f['alternative_explanations'] and f['intervention_risk'] in op.RISKS
    d = doc_of(busy_snapshot())
    for g in d['groups']:
        for k in ('observed', 'why_it_matters', 'evidence_level', 'possible_mechanism', 'alternative_explanations',
                  'suggested_intervention', 'risks', 'verification_plan', 'scope'):
            assert g[k], (g['id'], k)


GENERIC = ('consider optimi', 'optimize your', 'optimise your', 'improve efficiency', 'reduce usage', 'reduce token', 'best practice',
           'be mindful', 'review your', 'monitor usage', 'use fewer tokens', 'be more efficient', 'general advice', 'as needed')


def test_action_text_is_specific_not_generic_advice(monkeypatch):
    for f in _every_rule_findings(monkeypatch):
        a = f['recommendation']['action']
        assert not any(p in a.lower() for p in GENERIC), (f['id'], a)
        assert len(a.split()) >= 8 and a.endswith('.'), (f['id'], a)
    d = doc_of(busy_snapshot())
    assert not any(p in g['suggested_intervention'].lower() for g in d['groups'] for p in GENERIC)


def test_text_default_shows_groups_and_all_reaches_findings():
    d = doc_of(busy_snapshot())
    text, full = op.render(d), op.render(d, show_all=True)
    assert 'PROBLEM 1' in text and 'PRIORITY' not in text and 'Possible cause' in text
    assert 'PRIORITY 1' in full and 'PROBLEM' not in full
    assert len(op.render(d, top=1).split('PROBLEM ')) == 2
    g = d['groups'][0]
    assert op.explain(d, g['id']) is g and op.explain(d, d['findings'][0]['id']) is d['findings'][0]


def test_every_emitted_rule_has_declared_meta():
    """finding() looks up cause/alternatives/risk by rule; a rule added without META would crash only when it fires."""
    import inspect
    import re
    # every rule id passed as the first argument of a `finding(` call, including multi-line calls and the R15 helper
    emitted = set(re.findall(r"finding\(\s*'(R\d+)'", inspect.getsource(op)))
    declared = {k.split(':')[0] for k in op.META}
    assert emitted and emitted <= declared, sorted(emitted - declared)
    assert {'R13', 'R14', 'R15'} <= declared


# ---- subscription wording and metrics (no money, no quota claims) --------------------------------------------------
# EXPECTED (written before the first run):
#  W  no string emitted by any rule/group/text view claims money saved, a share of an account limit, remaining quota
#     or a guaranteed effect; a "reduction/saving estimate" string must say "proxy, not billing" or "observed weighted".
#  P  14 sessions x (150K call: 149K read, 1K write; 135K call: 20K read, 115K write; 100 output each):
#     input 285K/session; cache_write 116/285 = 0.407; uncached input 116/285 = 0.407 (writes are all of the uncached input);
#     output share = 2,800 / (14 x 285,000 + 2,800); sessions=14, equal sessions -> top session share 1/14.
#     Rows with unknown cache fields give None shares, never 0.
#  U  7 earlier active days at 1,000 weighted/day-ish and 3 window days at 2x -> change_ratio ~ +1.0; with only 2 earlier
#     active days -> baseline unstated (None) and the text says so. quota is always 'not_observable'.

BANNED = (r'save \$', r'saves \$', r'you will save', r'guarantee', r'free up (your )?quota', r'frees up', r'\$\s?\d',
          r'\d\s?% of (your|the) (account|plan|subscription|quota|limit)', r'(prevent|avoid|reduce|eliminate)s? (the )?rate.?limit',
          r'rate.?limit(ing|s)? will', r'remaining (quota|capacity)', r'exact(ly)? (saving|saved|money|cost)')
FRAMING = re.compile(r'estimated (reduction|saving)|(reduce|reduction)[sd]? (of|by) ', re.I)


def strings_of(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield from strings_of(k)
            yield from strings_of(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from strings_of(x)


def wording_violations(texts):
    out = []
    for s in texts:
        low = s.lower()
        denial = 'not visible' in low or 'not observable' in low or 'never' in low or 'no ' in low  # a sentence denying the claim is fine
        for p in BANNED:
            if re.search(p, low) and not (denial and p.startswith('remaining')):
                out.append((p, s[:120]))
        if FRAMING.search(s) and 'proxy, not billing' not in low and 'observed weighted' not in low:
            out.append(('estimate without framing', s[:120]))
    return out


def test_wording_guard_over_every_rule_group_and_text_view(monkeypatch):
    fs = _every_rule_findings(monkeypatch)
    d = doc_of(busy_snapshot())
    texts = list(strings_of(fs)) + list(strings_of(d)) + op.render(d, show_all=True).splitlines() + op.render(d).splitlines()
    for x in fs + d['findings']:
        texts += op.render_finding(dict(x, priority=1), full=True)
    for g in d['groups']:
        texts += op.render_group(g, d, full=True)
    assert len(texts) > 200
    assert wording_violations(texts) == []
    assert wording_violations(['You will save $40 a month.', 'Cuts 12% of your quota.', 'Guaranteed to free up your quota.',
                               'Estimated reduction of 30%.']) != []  # the guard itself bites
    assert wording_violations(['Estimated reduction of 30% (observed weighted units, a proxy, not billing).']) == []


def test_pressure_breakdown_is_the_findings_own_scope_and_unknown_is_not_zero():
    rows = []
    for i in range(14):
        rows.append(row(f's{i}', 0, T0 + i * 100, 150_000, read=149_000, write=1_000))
        rows.append(row(f's{i}', 1, T0 + i * 100 + 20, 135_000, read=20_000, write=115_000))
    d = doc_of(snap(rows=rows))
    (f,) = [f for f in d['findings'] if f['rule'] == 'R04']
    p = f['impact']['pressure']
    assert p['sessions'] == 14 and p['calls'] == 28 and p['input_tokens'] == 14 * 285_000
    assert p['cache_write_share_of_input'] == round(116 / 285, 4) == p['uncached_input_share_of_input']
    assert p['output_share_of_tokens'] == round(2_800 / (14 * 285_000 + 2_800), 4) and p['top_session_share_of_weighted'] == round(1 / 14, 4)
    assert f['impact']['additive'] is False and any('Pressure in these sessions' in x for x in op.render_finding(f))
    # a route that reports no cache fields: shares unknown, not zero
    s = snap(rows=[dict(r, cached_input_tokens=None, cache_write_tokens=None) for r in rows])
    q = op.pressure(s, list(s.by_session))
    assert q['cache_write_share_of_input'] is None and q['uncached_input_share_of_input'] is None and q['output_share_of_tokens'] > 0


def test_usage_context_baseline_is_the_users_own_and_abstains_when_thin():
    day = 86400
    win = [row(f'w{i}', 0, NOW - (i + 1) * day, 20_000, read=0, write=0) for i in range(3)]
    base = lambda n: [row(f'b{i}', 0, NOW - (10 + i) * day, 10_000, read=0, write=0) for i in range(n)]
    d = doc_of(snap(rows=win, base_rows=base(7)))
    u = d['usage_context']
    assert u['active_days'] == 3 and u['baseline']['active_days'] == 7 and u['baseline']['change_ratio'] == pytest.approx(1.0, abs=0.1)
    assert u['subscription_quota'] == 'not_observable' and 'not visible' in u['note']
    text = op.render(d)
    assert 'vs your own 7 earlier active days' in text and 'Subscription quota: not observable' in text and 'proxy, not billing' in text
    thin = doc_of(snap(rows=win, base_rows=base(2)))
    assert thin['usage_context']['baseline']['change_ratio'] is None and 'no baseline yet' in op.render(thin)
    assert doc_of(snap(rows=[]))['usage_context'] is None
    assert errors(d, SCHEMA) == []


def test_exposure_split_takes_only_the_later_calls_it_needs():
    """Each result is apportioned over the `later_calls` calls after it (by start time); a session's other calls,
    before it or past that count, never contribute. Regression for the per-result tail copy (quadratic per session)."""
    from tokenscope.optimise import exposure_split

    def call(inp, cr, cw):
        return dict(input_tokens=inp, cached_input_tokens=cr, cache_write_tokens=cw)
    starts = [10, 20, 30, 40, 50]
    calls = [call(100, 100, 0), call(100, 50, 50), call(100, 0, 0), call(0, 0, 0), call(100, 100, 0)]

    class S:
        def calls_index(self):
            return {'s': (starts, calls)}
    r = dict(session='s', chars=400, later_calls=3, ts=15)  # 100 tokens; the calls at 20, 30, 40
    out = exposure_split(S(), [r])
    assert (out['cache_read_tokens'], out['cache_write_tokens'], out['uncached_tokens'], out['unattributed_tokens']) \
        == (50, 50, 100, 100)  # the 0-input call at 40 is unattributed; the call at 50 is past later_calls
    r['later_calls'] = 9  # more later calls than the ledger has: the shortfall is unattributed, never guessed
    out = exposure_split(S(), [r])
    assert out['unattributed_tokens'] == 100 * (1 + 9 - 4) and out['cache_read_tokens'] == 150
