"""Phases F/G/H of `tokenscope optimise`: tool exposure honesty (R01/R02/R15), latency (R13), project scope (R14, --project).

Labelled fixtures. EXPECTATIONS are fixed before the code is run against them:

  fixture                        expected
  -----------------------------  ---------------------------------------------------------------------------------
  missing_timing                 R13 abstains; availability request_timing/decode/total all 'unavailable'
  claude_code_source             R13 abstains; every timing level 'unavailable' (transcripts have no request timing)
  mixed_sources                  R13 fires for the hermes group only; claude-code stays 'unavailable' in the matrix
  decode_vs_proxy                decode interval + token counts -> basis 'decode_interval'; stream too short -> proxy
  too_few_calls                  29 comparable calls: R13 abstains (min sample 30)
  reread_unchanged               12 identical reads, nothing between -> R02 'inferred'
  reread_after_edit              same reads with a write/edit tool between each -> R02 abstains
  reread_after_shell             same reads with a command between each -> R02 'insufficient_evidence', observation
  size_changed                   different sizes -> excluded (range or changed file: indistinguishable)
  malformed_rows                 bad results / latency rows are skipped and counted; no rule raises
  exposure_split                 cache read / write / uncached tokens come from per-call fields; the rest is unattributed
  project_unavailable            no state.db metadata (Claude Code, SDK) -> status attribution_unavailable, no findings
  project_reliable               cache-write-heavy project vs 2 comparables -> R14 finding, explicit attribution
  project_mostly_unallocated     < 80% of calls attributed -> R14 abstains; unallocated work is reported, not assigned
"""

import json
import re
from pathlib import Path

import pytest

from tokenscope import optimise as op

NOW = 1_800_000_000.0
T0 = NOW - 3 * 86400
ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / 'schemas' / 'recommendations.json').read_text(encoding='utf-8'))


def row(sid, i, start, prompt=10_000, read=9_000, write=500, out=100, profile='coder', model='m', dur=5.0, timed=False,
        first=None, outcome='success', rid=None):
    return dict(event_id=f'{sid}-{i}', kind='main', session_id=sid, profile=profile, model=model, started_at=start,
                ended_at=None if dur is None else start + dur, input_tokens=prompt, output_tokens=out, cached_input_tokens=read,
                cache_write_tokens=write, retry_count=0, outcome=outcome, error_type=None, request_id=rid, timed=timed,
                first_chunk_at=first)


def timed_rows(n, ttfc=5.0, gen=2.0, out=200, profile='coder', model='m', sid='t', base=T0):
    """n successful, streamed calls: first chunk after `ttfc`, then `gen` seconds of decoding."""
    return [row(sid, i, base + 100 * i, out=out, profile=profile, model=model, dur=ttfc + gen, timed=True, first=base + 100 * i + ttfc)
            for i in range(n)]


def res(sid, tool, chars, ts, later=3, path=None, bounded=False, **kw):
    return dict(session=sid, tool=tool, chars=chars, ts=ts, later_calls=later, bounded=bounded, path=path, unreferenced=False, **kw)


def snap(**kw):
    kw.setdefault('now', NOW)
    return op.Snapshot.of(**kw)


def doc_of(s, **kw):
    return op.build(None, snap=s, days=s.days, now=s.now, **kw)


def validate(doc):
    from test_optimise import errors  # the repo's no-dependency schema checker
    return errors(doc, SCHEMA)


# ---- G: latency ----------------------------------------------------------------------------------------------------

def test_missing_timing_abstains_and_reports_unavailable():
    s = snap(rows=[row('a', i, T0 + 100 * i) for i in range(40)])  # ledger without request_timing: timed=False
    assert op.r13_latency(s) == []
    m = op.capabilities(s)['hermes']
    assert (m['request_timing'], m['pre_generation_delay'], m['decode_throughput'], m['tool_time']) == ('unavailable',) * 4
    assert m['total_duration'] == 'available'  # start/end are recorded; only the first-chunk stamp is missing
    s2 = snap(rows=[row('a', i, T0 + 100 * i, dur=None) for i in range(40)])
    assert op.capabilities(s2)['hermes']['total_duration'] == 'unavailable'


def test_claude_code_source_has_no_request_timing_and_is_never_fabricated():
    rows = [row('c', i, T0 + 100 * i, profile='agent:claude-code', dur=None) for i in range(40)]
    s = snap(rows=rows, source='claude-code')
    assert op.r13_latency(s) == []
    m = op.capabilities(s)['claude-code']
    assert all(m[k] == 'unavailable' for k in ('request_timing', 'pre_generation_delay', 'decode_throughput', 'total_duration', 'tool_time'))


def test_mixed_sources_only_the_timed_source_is_judged():
    rows = timed_rows(35) + [row('c', i, T0 + 100 * i, profile='agent:claude-code', dur=None) for i in range(35)]
    s = snap(rows=rows, source='all')
    (f,) = op.r13_latency(s)
    assert {g['source'] for g in f['observation']['groups']} == {'hermes'}
    cap = op.capabilities(s)
    assert cap['hermes']['request_timing'] == 'available' and cap['hermes']['decode_throughput'] == 'available'
    assert cap['claude-code']['request_timing'] == 'unavailable' and cap['claude-code']['total_duration'] == 'unavailable'
    assert f['evidence_level'] == 'observed' and f['status'] == 'observation'
    assert f['observation']['tool_time'].startswith('unavailable')
    text = json.dumps(f).lower()
    assert 'no claim is made about any other model or provider' in text


def test_throughput_is_decode_rate_only_when_the_decode_interval_exists():
    (f,) = op.r13_latency(snap(rows=timed_rows(30, ttfc=5.0, gen=2.0, out=200)))
    tp = f['observation']['groups'][0]['output_tokens_per_s']
    assert tp['basis'] == 'decode_interval' and tp['p50'] == 100.0  # 200 tokens / 2 s
    (f,) = op.r13_latency(snap(rows=timed_rows(30, ttfc=5.0, gen=0.1, out=200)))  # stream too short for a decode rate
    tp = f['observation']['groups'][0]['output_tokens_per_s']
    assert tp['basis'] == 'broader_total_duration_proxy' and tp['note'] and tp['p50'] == pytest.approx(200 / 5.1, rel=0.01)


def test_comparable_group_needs_a_minimum_sample_and_a_waiting_majority():
    assert op.r13_latency(snap(rows=timed_rows(29))) == []                       # 29 < 30 calls
    assert op.r13_latency(snap(rows=timed_rows(40, ttfc=1.0, gen=9.0))) == []    # decode dominates: nothing to say
    mixed = timed_rows(20) + timed_rows(20, model='other', sid='u')              # 20 + 20: no comparable group reaches 30
    assert op.r13_latency(snap(rows=mixed)) == []


def test_malformed_latency_rows_are_skipped_not_fabricated():
    bad = [dict(row('b', 1, T0), started_at=None), dict(row('b', 2, T0), started_at='soon'), 'junk', dict(row('b', 3, T0), ended_at=float('nan'))]
    s = snap(rows=[], latency_rows=timed_rows(35) + bad)
    (f,) = op.r13_latency(s)
    assert f['observation']['malformed_rows_skipped'] >= 2 and f['observation']['groups'][0]['calls'] == 35


# ---- F: R02 repeated reads -----------------------------------------------------------------------------------------

def reads(n=12, edit_between=None, size=8_000, sizes=None, tool_between=None):
    out, t = [], T0
    for i in range(n):
        out.append(res('a', 'read_file', sizes[i] if sizes else size, t, path='src/x.py'))
        t += 1
        if edit_between:
            out.append(res('a', edit_between, 100, t, family='other' if edit_between == 'terminal' else None))
            t += 1
    return out


def long_rows(sid='a'):
    return [row(sid, i, T0 + 30 * i, prompt=130_000, read=129_000, write=1_000) for i in range(12)]


def test_reread_unchanged_is_inferred_never_waste():
    (f,) = op.r02_repeated_reads(snap(rows=long_rows(), results=reads()))
    assert f['evidence_level'] == 'inferred' and f['observation']['identical_size_no_command_between'] == 11
    assert 'waste' not in f['title'].lower() and any('never counted as waste' in x for x in f['limitations'])


def test_reread_after_edit_is_a_legitimate_reread():
    assert op.r02_repeated_reads(snap(rows=long_rows(), results=reads(edit_between='Edit'))) == []
    assert op.r02_repeated_reads(snap(rows=long_rows(), results=reads(edit_between='write_file'))) == []


def test_reread_after_shell_command_is_downgraded():
    (f,) = op.r02_repeated_reads(snap(rows=long_rows(), results=reads(edit_between='terminal')))
    assert f['evidence_level'] == 'insufficient_evidence' and f['status'] == 'observation'
    assert f['observation']['identical_size_after_shell_command'] == 11 and f['observation']['identical_size_no_command_between'] == 0


def test_reread_with_size_change_is_excluded_as_range_or_changed_file():
    assert op.r02_repeated_reads(snap(rows=long_rows(), results=reads(sizes=[8_000 + i for i in range(12)]))) == []


def test_repeated_discovery_is_a_candidate_not_a_finding_of_waste():
    rs = [res('a', 'search_files', 8_000, T0 + i) for i in range(12)]
    (f,) = op.r15_tool_candidates(snap(rows=long_rows(), results=rs))
    assert f['rule'] == 'R15' and f['scope']['candidate'] is True and f['evidence_level'] == 'inferred' and f['status'] == 'observation'
    assert op.r15_tool_candidates(snap(rows=long_rows(), results=[res('a', 'search_files', 8_000, T0 + i) if i % 2 else res('a', 'Edit', 5, T0 + i) for i in range(12)])) == []


def test_compaction_and_web_candidates_need_recurrence():
    big = [res('a', 'mcp__docs__fetch', 100_000, T0 + i, later=4, bounded=True) for i in range(3)]
    fs = op.r15_tool_candidates(snap(rows=long_rows(), results=big))
    assert [f['observation']['tool'] for f in fs] == ['mcp:docs'] and 'compaction' in fs[0]['title']
    assert op.r15_tool_candidates(snap(rows=long_rows(), results=big[:2])) == []
    web = [res('a', 'web_extract', 40_000, T0 + i) for i in range(5)]
    (w,) = op.r15_tool_candidates(snap(rows=long_rows(), results=web))
    assert 'retrieval' in w['title'] and w['status'] == 'observation'


# ---- F: exposure split and malformed rows --------------------------------------------------------------------------

def test_exposure_split_uses_recorded_cache_fields_and_names_the_rest_unattributed():
    rows = [row('a', i, T0 + 10 * i, prompt=1_000, read=800, write=100) for i in range(6)]  # 80% read, 10% write, 10% fresh
    r = [res('a', 'read_file', 4_000, T0 - 1, later=4)]                                        # 1000 tokens, 4 later calls
    sp = op.exposure_split(snap(rows=rows), r)
    assert (sp['cache_read_tokens'], sp['cache_write_tokens'], sp['uncached_tokens'], sp['unattributed_tokens']) == (3200, 400, 400, 0)
    sub = op.exposure_split(snap(rows=rows), [res('a:agent7', 'read_file', 4_000, T0 - 1, later=4)])  # a subagent has no ledger session
    assert sub == dict(sub, cache_read_tokens=0, unattributed_tokens=4_000)
    short = op.exposure_split(snap(rows=rows[:2]), r)  # only 2 of the 4 later calls are in the ledger
    assert short['unattributed_tokens'] == 2_000 and short['cache_read_tokens'] == 1_600
    nocache = [dict(x, cached_input_tokens=None, cache_write_tokens=None) for x in rows]
    assert op.exposure_split(snap(rows=nocache), r)['unattributed_tokens'] == 4_000


def test_r01_labels_exposure_as_upper_bound_with_split_and_boundaries():
    rs = [res('a', 'mcp__docs__fetch', 120_000, T0 + i, later=5) for i in range(4)]
    (f,) = op.r01_tool_output(snap(rows=long_rows(), results=rs))
    o = f['observation']
    assert f['impact']['qualifier'] == 'upper_bound' and f['impact']['basis'].startswith('upper-bound context exposure')
    assert o['compaction']['results_without_boundary'] == 4 and o['attribution_impossible']
    sp = o['exposure_split']
    assert sp['cache_read_tokens'] > 0 and sum(v for k, v in sp.items() if k.endswith('_tokens')) == pytest.approx(o['estimated_reread_tokens'], abs=5)


def test_malformed_tool_results_are_skipped_and_counted():
    bad = [None, 'x', dict(session='a', tool=None, chars=5, ts=T0, later_calls=1, bounded=False),
           dict(session='a', tool='read_file', chars='big', ts=T0, later_calls=1, bounded=False),
           res('a', 'read_file', 8_000, 'noon', path='x.py'), dict(res('a', 'read_file', 8_000, T0), later_calls=-1)]
    s = snap(rows=long_rows(), results=reads() + bad)
    assert s.bad_results == 5 and s.rs
    doc = doc_of(s)
    assert doc['rule_errors'] == [] and not validate(doc)
    assert any(f['rule'] == 'R02' for f in doc['findings'])


# ---- H: project scope ----------------------------------------------------------------------------------------------

def meta_for(**projects):
    return {f'{p}-{i}': dict(model='m', cwd=f'C:/Users/ben/secret/{p}', root=f'C:/Users/ben/secret/{p}', parent=None)
            for p in projects for i in range(projects[p])}


def project_rows(name, sessions, per=15, write=500):
    return [row(f'{name}-{i}', j, T0 + 60 * (j + 100 * i), prompt=10_000, read=9_000 - write + 500, write=write, profile='coder')
            for i in range(sessions) for j in range(per)]


def test_project_attribution_unavailable_without_session_metadata():
    rows = [row('c', i, T0 + 60 * i, profile='agent:claude-code', dur=None) for i in range(40)]
    d = doc_of(snap(rows=rows, source='claude-code'), project='proj')
    assert d['project']['status'] == 'attribution_unavailable' and d['findings'] == []
    assert d['project']['unallocated']['calls'] == 40 and d['project']['attribution_sessions']['unavailable'] == 1
    assert d['observed']['calls'] == 0  # nothing was silently assigned to the requested project
    assert not validate(d) and 'proj' in op.render(d)


def test_project_not_found_lists_known_labels_only():
    s = snap(rows=project_rows('alpha', 3), meta=meta_for(alpha=3))
    d = doc_of(s, project='missing')
    assert d['project']['status'] == 'not_found' and [p['project'] for p in d['project']['projects']] == ['alpha']
    assert d['findings'] == [] and 'alpha' in op.render(d)


def test_project_with_disproportionate_cache_writes_is_reported_with_explicit_attribution():
    rows = project_rows('hot', 3, write=4_000) + project_rows('b', 3) + project_rows('c', 3)
    s = snap(rows=rows, meta=meta_for(hot=3, b=3, c=3))
    d = doc_of(s, project='hot')
    assert d['project']['status'] == 'ok' and not validate(d)
    (f,) = [f for f in d['findings'] if f['rule'] == 'R14']
    assert f['scope']['project'] == 'hot' and f['scope']['project_attribution'] == 'explicit' and f['evidence_level'] == 'observed'
    assert f['observation']['comparable_projects'] == 2 and f['observation']['unallocated_calls'] == 0
    assert d['observed']['calls'] == 45  # rules ran on that project's work only
    assert 'Users' not in json.dumps(d) and 'secret' not in json.dumps(d)  # base name only, never a path
    other = doc_of(s, project='b')
    assert not [f for f in other['findings'] if f['rule'] == 'R14']


def test_cwd_only_attribution_is_labelled_inferred_and_downgrades_the_finding():
    meta = {k: dict(v, root=None) for k, v in meta_for(hot=3, b=3, c=3).items()}
    s = snap(rows=project_rows('hot', 3, write=4_000) + project_rows('b', 3) + project_rows('c', 3), meta=meta)
    (f,) = [f for f in doc_of(s, project='hot')['findings'] if f['rule'] == 'R14']
    assert f['scope']['project_attribution'] == 'inferred' and f['evidence_level'] == 'inferred'


def test_project_findings_abstain_when_most_work_is_unallocated():
    rows = project_rows('hot', 3, write=4_000) + project_rows('b', 3) + project_rows('c', 3) + project_rows('orphan', 30)  # no meta
    s = snap(rows=rows, meta=meta_for(hot=3, b=3, c=3))
    d = doc_of(s, project='hot')
    assert d['project']['status'] == 'ok' and not [f for f in d['findings'] if f['rule'] == 'R14']
    assert d['project']['unallocated']['calls'] == 450 and d['project']['unallocated']['share_of_calls'] > 0.5
    assert '450 calls' in op.render(d)


def test_project_tool_outputs_larger_than_comparable_projects():
    rows = project_rows('big', 3) + project_rows('b', 3) + project_rows('c', 3)
    results = [res(f'{p}-0', 'read_file', 40_000 if p == 'big' else 2_000, T0 + i, later=1, path=f'{p}/f{i}.py') for p in ('big', 'b', 'c') for i in range(12)]
    s = snap(rows=rows, meta=meta_for(big=3, b=3, c=3), results=results)
    fs = [f for f in doc_of(s, project='big')['findings'] if f['rule'] == 'R14']
    assert [f['category'] for f in fs] == ['project'] and 'tool outputs' in fs[0]['title']


@pytest.mark.parametrize('name', ['C:/Users/ben/proj', 'a/b', 'a\\b', '', 'x' * 65, 'a\nb'])
def test_project_argument_must_be_a_plain_name(name):
    assert not op.valid_project(name)
    with pytest.raises(ValueError):
        op.build(None, snap=snap(rows=[]), project=name)


def test_project_scope_reuses_the_snapshot_without_reloading(monkeypatch):
    from tokenscope import sources
    s = snap(rows=project_rows('a', 2), meta=meta_for(a=2))
    for fn in ('load_requests', 'load_sessions', 'load_tool_results', 'load_latency_rows'):
        monkeypatch.setattr(sources, fn, lambda *a, **k: pytest.fail('ledger reloaded'))
    assert doc_of(s, project='a')['project']['status'] == 'ok'


def test_full_document_with_new_rules_matches_the_schema():
    rows = timed_rows(35) + long_rows()
    d = doc_of(snap(rows=rows, results=reads() + [res('a', 'web_extract', 40_000, T0 + i) for i in range(5)]))
    assert not validate(d) and {'R02', 'R13', 'R15'} <= {f['rule'] for f in d['findings']}
    assert re.fullmatch(r'R13-[0-9a-f]{6}', next(f['id'] for f in d['findings'] if f['rule'] == 'R13'))
