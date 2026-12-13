import io
import json
import sys
from collections import Counter

from tokenscope import profile
from tokenscope.cli import main
from tokenscope.sources import sid8

T0 = 1_000_000.0


def row(sid, i, start, prompt, read, write, out=100, kind='main', profile_='coder', known=True, dur=5):
    return dict(event_id=f'{sid}-{i}', kind=kind, session_id=sid, profile=profile_, model='m', started_at=start,
                ended_at=start + dur, input_tokens=prompt if known else None, output_tokens=out if known else None,
                cached_input_tokens=read if known else None, cache_write_tokens=write if known else None)


def result(sid, tool, chars, ts, later=3, path=None):
    return dict(session=sid, tool=tool, chars=chars, ts=ts, later_calls=later, bounded=False, path=path)


def fixture():
    """Session 'a': 5 calls, growing, one idle rebuild (call 4), one unknown-usage call; session 'b' small."""
    rows = [row('a', 0, T0, 10_000, 0, 10_000), row('a', 1, T0 + 20, 20_000, 10_000, 10_000),
            row('a', 2, T0 + 40, 0, 0, 0, known=False), row('a', 3, T0 + 60, 140_000, 0, 139_000, dur=5),
            row('a', 4, T0 + 1000, 150_000, 0, 149_000),  # 935 s idle gap, full rewrite
            row('b', 0, T0 + 5, 5_000, 4_000, 800, profile_='default')]
    results = [result('a', 'read_file', 8_000, T0 + 7, path='src/x.py'), result('a', 'read_file', 8_000, T0 + 27, path='src/x.py'),
               result('a', 'mcp__docs__search', 100_000, T0 + 47), result('b', 'terminal', 400, T0 + 6)]
    return rows, results


def test_build_aggregate_sections_unknown_not_zero():
    rows, results = fixture()
    d = profile.build(rows, {}, results, days=7)
    assert d['schema'] == 'tokenscope.profile.v1' and d['calls'] == 6 and d['sessions'] == 2
    u = d['usage']
    assert u['unknown_usage_calls'] == 1 and u['known_calls'] == 5
    assert u['parts']['cache_read']['tokens'] == 14_000 and u['parts']['cache_write']['tokens'] == 10_000 + 10_000 + 139_000 + 149_000 + 800
    assert u['parts']['output']['tokens'] == 500  # the unknown call adds nothing, not even 0 to a share
    assert abs(sum(p['share_pct'] for p in u['parts'].values()) - 100) < 0.5
    assert d['consumers']['tools'][0]['tool'] == 'mcp:docs'
    kinds = {f['kind'] for f in d['waste']['findings']}
    assert {'repeated_file_reads', 'idle_gap_cache_rebuilds'} <= kinds and any(k.startswith('results_over') for k in kinds)
    [s] = d['inefficient_sessions']
    assert s['session'] == sid8('a') and s['idle_rebuilds'] == 1 and 'context > 120K' in s['flags'] and s['unknown_usage_calls'] == 1
    assert '"a"' not in json.dumps(d)  # raw session ids are never emitted
    assert d['outcomes'] == dict(available=False, hint=profile.OUTCOME_HINT) and d['first_fix']
    json.dumps(d)


def test_all_unknown_is_unknown():
    d = profile.build([row('a', 0, T0, 0, 0, 0, known=False)], {}, [])
    assert d['weighted'] is None and d['usage']['parts']['output']['tokens'] is None and d['usage']['unknown_usage_calls'] == 1
    assert d['consumers']['available'] is False
    assert 'unknown' in profile.render(d)


def test_extra_result_sources_are_just_more_list_items():
    rows, results = fixture()
    extra = [result('a', 'Read', 4_000_000, T0 + 30)]  # e.g. a Claude Code transcript source
    d = profile.build(rows, {}, results + extra)
    assert d['consumers']['tools'][0]['tool'] == 'Read'


def test_render_order_and_ascii_fallback(monkeypatch):
    rows, results = fixture()
    d = profile.build(rows, {}, results)
    utf = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
    monkeypatch.setattr(sys, 'stdout', utf)
    text = profile.render(d)
    heads = ['WHERE THE CONTEXT WENT', 'TOP CONTEXT CONSUMERS', 'REPEATED FILE READS', 'EXPENSIVE TOOL OUTPUTS',
             'IDLE CACHE REBUILDS', 'INEFFICIENT SESSIONS', 'EFFICIENCY VS OUTCOMES', 'FIRST FIX']
    at = [text.index(h) for h in heads]
    assert at == sorted(at) and 'weighted units: proxy, not billing' in text and '▓' in text
    assert 'tokenscope outcome run --id ID -- pytest' in text
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(io.BytesIO(), encoding='ascii'))
    plain = profile.render(d)
    assert plain.isascii() and '#' in plain


def test_session_mode_timeline():
    rows, results = fixture()
    d = profile.build(rows, {}, results, days=7, session='a')
    assert d['mode'] == 'session' and d['session'] == sid8('a')
    tl = d['timeline']
    assert [t['index'] for t in tl] == [1, 2, 3, 4, 5] and tl[2]['usage_known'] is False and tl[2]['prompt_tokens'] is None
    assert tl[4]['rebuild'] == 'idle' and tl[4]['gap_s'] == 935 and tl[3]['rebuild'] == 'busy'  # a rewrite without an idle gap is not an idle rebuild
    assert tl[1]['tools'] == [dict(tool='read_file', calls=1, est_tokens=2000)]  # lands on the next call
    assert tl[3]['tools'][0]['tool'] == 'mcp:docs'
    assert d['totals']['idle_rebuilds'] == 1 and d['totals']['unknown_usage_calls'] == 1
    assert {f['kind'] for f in d['waste']['findings']} >= {'repeated_file_reads', 'idle_gap_cache_rebuilds'}
    text = profile.render_session(d)
    assert 'REBUILD after idle' in text and 'unknown' in text and 'FINDINGS IN THIS SESSION' in text


def test_resolve_session():
    rows, _ = fixture()
    assert profile.resolve_session(rows, 'a') == ('a', None)
    assert profile.resolve_session(rows, sid8('b')[:5]) == ('b', None)
    assert profile.resolve_session(rows, 'zz')[0] is None


def test_cli_exit_3_without_ledger(tmp_path, capsys):
    assert main(['profile', '--home', str(tmp_path)]) == 3
    assert 'no ledger' in capsys.readouterr().err


def test_unreported_cache_is_not_summed_as_zero():  # review #2
    u = profile.usage_split([row('a', 0, T0, 10_000, None, None)])
    assert u['cache_unreported_calls'] == 1 and u['parts']['uncached']['tokens'] == 0
    assert u['parts']['cache_unreported']['tokens'] == 10_000 and u['cache_read_share_of_input_pct'] is None
    assert 'cache not reported' in profile.render(profile.build([row('a', 0, T0, 10_000, None, None)], {}, []))


def test_incremental_append_is_not_a_rebuild_and_modes_agree():  # review #3, #4
    rows = [row('s', 0, T0, 50_000, 0, 50_000), row('s', 1, T0 + 10, 100_000, 60_000, 40_000 + 0),
            row('s', 2, T0 + 20, 140_000, 100_000, 40_000), row('s', 3, T0 + 30, 150_000, 0, 150_000)]
    rows[1]['cache_write_tokens'] = 40_000  # large write, but mostly cache hit
    tl = profile.build(rows, {}, [], session='s')
    assert [t['rebuild'] for t in tl['timeline']] == [None, None, None, 'busy']
    agg = profile.build(rows, {}, [])['inefficient_sessions'][0]
    assert tl['totals']['cache_rebuilds'] == 1 == agg['cache_rebuilds']


def test_empty_window():  # review #8
    d = profile.build([], {}, [])
    assert d['usage']['empty_window'] and d['weighted'] == 0 and d['usage']['input_tokens'] == 0
    assert 'no calls in the last 7d' in profile.render(d)


def test_window_days_type_is_stable():  # review #12
    assert profile.build([], {}, [], days=7.0)['window_days'] == 7 and isinstance(profile.build([], {}, [], days=7.0)['window_days'], int)
    assert profile.build([], {}, [], days=0.5)['window_days'] == 0.5


def test_non_bar_unicode_survives_ascii_stdout(monkeypatch):  # review #5
    rows, results = fixture()
    results[0]['path'] = 'src/caf\u00e9\u2603.py'
    results[1]['path'] = 'src/caf\u00e9\u2603.py'
    d = profile.build(rows, {}, results)
    d['first_fix'] = 'check caf\u00e9 \u2603'
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(io.BytesIO(), encoding='ascii'))
    assert profile.render(d).isascii() and profile.fit('caf\u00e9') == 'caf?'
    monkeypatch.setattr(sys, 'stdout', io.TextIOWrapper(io.BytesIO(), encoding='cp1252'))
    assert '\u2603' not in profile.fit('\u2603 \u2593')


def test_outcome_lines_unknown_overlap_ci_none_small_sample():  # review #7, #10
    base = dict(tasks=4, passed=2, failed=2, joined=4, joined_successes=2, unjoined=0, unknown_usage=1, total_weighted=10,
                weighted_per_success=5, weighted_per_success_text='5', weighted_per_success_ci95=None, overlapping_tasks=2,
                small_sample=True, min_reliable_n=10, pass_rate=0.5)
    d = profile.build(*fixture()[:1], {}, [], outcomes=base)
    text = profile.render(d)
    assert '1 joined tasks with unknown usage; 2 overlapping' in text and 'no interval' in text and 'small sample' in text


def test_anomaly_flag_needs_peers_and_threshold():  # review #10
    def sessions(n, big):
        rows = [row(f's{i}', 0, T0 + i, 1000 + i, 0, 0, out=100) for i in range(n)]
        rows.append(row('huge', 0, T0 + 99, big, 0, 0, out=100))
        return profile._flag(profile._sessions(rows, {}, {}))
    flags = lambda ss: next(s for s in ss if s['session'] == sid8('huge'))['flags']
    assert 'anomalous vs other sessions' in flags(sessions(8, 10_000_000))
    assert 'anomalous vs other sessions' not in flags(sessions(8, 1_010))  # within the spread
    assert 'anomalous vs other sessions' not in flags(sessions(5, 10_000_000))  # fewer than 7 peers


def test_resolve_session_ambiguous():  # review #10
    rows = [row(f'x{i}', 0, T0, 1, 0, 0) for i in range(40)]
    firsts = Counter(sid8(f'x{i}')[0] for i in range(40))
    prefix, n = firsts.most_common(1)[0]
    assert n > 1  # a one-character prefix must collide
    got, why = profile.resolve_session(rows, prefix)
    assert got is None and 'ambiguous' in why


def test_timeline_elision(monkeypatch):  # review #10
    rows = [row('l', i, T0 + i * 10, 1000 + i, 1000, 0) for i in range(profile.TIMELINE_ROWS + 30)]
    rows[40]['cache_write_tokens'] = 60_000  # a flagged call in the middle
    text = profile.render_session(profile.build(rows, {}, [], session='l'))
    assert 'calls omitted' in text and len(text.splitlines()) < len(rows)


def test_outcome_store_absent_is_silent_but_errors_are_not(tmp_path):  # review #9
    import types
    args = types.SimpleNamespace(results=None, days=7)
    assert profile._load_outcomes(tmp_path, args, [], {}, {}) == (None, None)
    (tmp_path / 'tokenscope').mkdir()
    (tmp_path / 'tokenscope' / 'outcomes.jsonl').write_text('{"id": 1, "passed": "maybe"}\n', encoding='utf-8')
    _, note = profile._load_outcomes(tmp_path, args, [], {}, {})
    assert note and note.startswith('outcomes unavailable')


def test_cli_session_straddling_window_is_not_truncated(tmp_path, capsys, monkeypatch):  # review #6
    import sqlite3
    out = tmp_path / 'h'
    assert main(['demo', '--out', str(out), '--now', '1780000000', '--days', '3']) == 0
    with sqlite3.connect(out / 'tokenscope' / 'ledger.sqlite3') as db:
        sid, n, lo, hi = db.execute('SELECT session_id, COUNT(*), MIN(started_at), MAX(started_at) FROM requests '
                                    'GROUP BY session_id HAVING COUNT(*) > 10 LIMIT 1').fetchone()
    mid = (lo + hi) / 2
    monkeypatch.setattr(profile.time, 'time', lambda: mid + 86400)  # cutoff (days=1) lands mid-session
    capsys.readouterr()
    assert main(['profile', '--home', str(out), '--days', '1', '--json']) == 0
    seen = json.loads(capsys.readouterr().out)
    assert main(['profile', '--home', str(out), '--days', '1', '--session', sid8(sid), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['totals']['calls'] == n  # all calls, though some precede the window
    assert seen['calls'] > 0


def test_profile_reads_only_its_columns_with_identical_output(tmp_path, capsys, monkeypatch):
    """profile loads a column subset. Every key the report reads from a ledger row (aggregate, session, and the outcome
    join the demo's outcomes.jsonl feeds, aggregate run only: session mode has no outcomes block) must be one of COLUMNS or the loader's own 'profile' tag, whether it is read
    with [], get or `in`; and the output must equal the one built from every column."""
    import sqlite3
    from tokenscope import sources
    out = tmp_path / 'h'
    assert main(['demo', '--out', str(out), '--now', '1780000000', '--days', '3']) == 0
    monkeypatch.setattr(profile.time, 'time', lambda: 1780000000 + 3600)
    accessed, full = set(), [False]
    real = sources.load_requests

    class Rec(dict):  # records every key a consumer looks at, including .get() fallbacks that would hide a missing column
        def __getitem__(self, k):
            accessed.add(k)
            return dict.__getitem__(self, k)

        def get(self, k, *default):
            accessed.add(k)
            return dict.get(self, k, *default)

        def __contains__(self, k):
            accessed.add(k)
            return dict.__contains__(self, k)

        def _unrecorded(self, *a, **k):  # any whole-row access would hide which columns are read: surface it
            raise AssertionError('profile read a ledger row as a whole; record the keys it needs in COLUMNS and extend Rec')

        keys = items = values = copy = __iter__ = _unrecorded

    def spy(home, only=None, since=None, columns=None):
        assert full[0] or columns == profile.COLUMNS
        return [Rec(r) for r in real(home, only, since, columns=None if full[0] else columns)]

    monkeypatch.setattr(profile.sources, 'load_requests', spy)

    def run(*argv):
        capsys.readouterr()
        assert main(['profile', '--home', str(out), '--json', *argv]) == 0
        return json.loads(capsys.readouterr().out)

    with sqlite3.connect(out / 'tokenscope' / 'ledger.sqlite3') as db:
        sid = db.execute('SELECT session_id FROM requests GROUP BY session_id ORDER BY COUNT(*) DESC LIMIT 1').fetchone()[0]
        schema = {r[1] for r in db.execute('PRAGMA table_info(requests)')}
    assert set(profile.COLUMNS) <= schema
    aggregate = run('--days', '5')
    assert aggregate['outcomes']['available'], 'the demo outcomes must reach the join'
    for argv in (('--days', '5'), ('--days', '5', '--session', sid8(sid))):
        full[0] = True
        wide = run(*argv)
        full[0] = False
        assert run(*argv) == wide
    assert accessed <= set(profile.COLUMNS) | {'profile'}, accessed - set(profile.COLUMNS)
    assert {'session_id', 'started_at', 'input_tokens', 'output_tokens', 'event_id', 'profile'} <= accessed  # the recorder saw real reads
