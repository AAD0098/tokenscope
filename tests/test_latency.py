"""latency: stream timing recorded from post_api_request's first_chunk_at, and the per-model report over it."""
import json
import math
import sqlite3
from contextlib import closing

import pytest

from tokenscope import core, latency, sources
from tokenscope.cli import main
from tokenscope.core import record
from tokenscope.observer import Observer

T0 = 1_800_000_000.0
N = [0]


def call(db, start, first=..., end=None, out=100, model='m1', retry=0, inp=1000, read=0, **extra):
    """One main call. first=... leaves first_chunk_at out of the payload (a Hermes without it)."""
    N[0] += 1
    p = {'api_request_id': f'r{N[0]}', 'session_id': 's', 'started_at': start, 'ended_at': end if end else start + 5,
         'model': model, 'provider': 'p', 'retry_count': retry,
         'usage': {'input_tokens': inp - read, 'cache_read_tokens': read, 'cache_write_tokens': 0,
                   'output_tokens': out, 'prompt_tokens': inp}, **extra}
    if first is not ...:
        p['first_chunk_at'] = first
    assert record(db, 'post_api_request', p)


def rows(db):
    with closing(sqlite3.connect(db)) as c:
        return c.execute('SELECT event_id, first_chunk_at, finish_reason FROM request_timing').fetchall()


def test_project_carries_timing_only_when_reported():
    base = {'api_request_id': 'a', 'session_id': 's', 'started_at': T0, 'ended_at': T0 + 2}
    assert core.project('post_api_request', base).timing is None  # key absent: not reported
    r = core.project('post_api_request', {**base, 'first_chunk_at': T0 + 0.5, 'finish_reason': 'stop'})
    assert r.timing == (T0 + 0.5, 'stop') and len(r) == 21  # the requests row itself is unchanged
    assert core.project('post_api_request', {**base, 'first_chunk_at': None}).timing == (None, None)  # not streamed
    assert core.project('post_api_request', {**base, 'first_chunk_at': 'soon'}).timing is None  # garbage: unknown
    aux = {**base, 'first_chunk_at': T0 + 0.5, 'task': 'compression'}
    assert core.project('post_auxiliary_call', aux).timing is None  # only main calls carry it


def test_record_writes_timing_and_prune_removes_it(tmp_path, monkeypatch):
    db = tmp_path / 'ledger.sqlite3'
    call(db, T0, first=T0 + 1.25, finish_reason='stop')
    call(db, T0 + 10)  # no first_chunk_at -> no timing row
    assert [r[1:] for r in rows(db)] == [(T0 + 1.25, 'stop')]
    with closing(sqlite3.connect(db)) as c:  # expire everything, then let a writer prune
        c.execute('UPDATE request_receipts SET retain_until = 0')
        c.commit()
    with closing(core.connect_writer(db)) as w:
        while core.maintain(w, db, 1 << 30):
            pass
    assert rows(db) == []


def test_observer_path_writes_timing(tmp_path):
    db = tmp_path / 'ledger.sqlite3'
    obs = Observer(db)
    obs.callback('post_api_request')(api_request_id='x', session_id='s', started_at=T0, ended_at=T0 + 3,
                                     first_chunk_at=T0 + 0.4, finish_reason='tool_calls', usage={'output_tokens': 5})
    assert obs.close(timeout=15)
    assert [r[1:] for r in rows(db)] == [(T0 + 0.4, 'tool_calls')]


def test_downgrade_old_writer_then_observer_sweeps_orphans(tmp_path):
    db = tmp_path / 'ledger.sqlite3'
    call(db, T0, first=T0 + 1)
    call(db, T0 + 10, first=T0 + 11)
    keep = rows(db)[1][0] if rows(db)[0][1] == T0 + 1 else rows(db)[0][0]
    with closing(sqlite3.connect(db)) as c:  # an older release on this ledger: positional insert, prune w/o timing
        c.execute(f"INSERT INTO requests ({', '.join(core.REQUEST_COLUMNS)}) VALUES ({','.join('?' * 21)})",
                  ('old', 'r-old', 'main', 'success', 's', None, None, 'p', 'm1', None, None, T0 + 20, T0 + 21, 0,
                   None, None, 1, 1, 0, 0, 0))
        gone = c.execute('SELECT event_id FROM request_timing WHERE first_chunk_at = ?', (T0 + 1,)).fetchone()[0]
        c.execute('DELETE FROM requests WHERE event_id = ?', (gone,))
        c.execute('DELETE FROM request_receipts WHERE event_id = ?', (gone,))
        c.commit()
    assert len(rows(db)) == 2
    core.connect_writer(db).close()  # opening alone no longer sweeps (it is an anti-join; kept off the open path)
    assert len(rows(db)) == 2
    obs = Observer(db)
    obs.callback('post_api_request')(api_request_id='n', session_id='s', started_at=T0 + 30, ended_at=T0 + 31)
    assert obs.close(timeout=15)  # the writer thread's housekeeping sweeps once per connection
    assert [r[0] for r in rows(db)] == [keep]
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM requests WHERE event_id = 'old'").fetchone() == (1,)


def test_older_ledger_gains_the_table_and_reads_as_not_recorded(tmp_path):
    db = tmp_path / 'ledger.sqlite3'
    call(db, T0)
    with closing(sqlite3.connect(db)) as c:
        c.execute('DROP TABLE request_timing')
        c.execute('PRAGMA user_version = 0')  # a ledger from before the table is also from before versioning
        c.commit()
    loaded = sources.load_latency_rows(_home(tmp_path, db))
    assert [r['timed'] for r in loaded] == [0]
    d = latency.report(loaded, {})
    assert d['total']['timing']['not_recorded'] == 1 and d['groups'][0]['ttfc_s']['n'] == 0
    assert 'TTFC no timing' in latency.render(d) and 'no stream timing recorded yet' in latency.render(d)
    core.connect_writer(db).close()  # any writer open migrates
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='request_timing'").fetchone()


def _home(tmp_path, db):
    home = tmp_path / 'hermes'
    (home / 'tokenscope').mkdir(parents=True, exist_ok=True)
    target = home / 'tokenscope' / 'ledger.sqlite3'
    if not target.exists():
        target.write_bytes(db.read_bytes())
    return home


def test_median_ci_order_statistics():
    assert latency.median_ci([1, 2, 3, 4, 5]) is None  # n < 6: no 95% pair exists
    assert latency.median_ci([1, 2, 3, 4, 5, 6]) == [1, 6]  # 2 * 0.5**6 = 0.031 <= 0.05
    xs = list(range(1, 101))
    lo, hi = latency.median_ci(xs)
    # exact binomial: P(Bin(100, .5) <= 39) = 0.0176 <= 0.025 < P(<= 40) = 0.0284 -> [x(40), x(61)]
    assert (lo, hi) == (40, 61)
    big = list(range(2000))
    lo, hi = latency.median_ci(big)
    assert lo < 1000 < hi and hi - lo < 100


def test_report_separates_statuses_and_never_counts_unknown_as_zero(tmp_path):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    for i in range(6):  # clean: TTFC 1.0 .. 1.5 s, generation 4 s -> 25 tokens/s
        call(db, T0 + i * 10, first=T0 + i * 10 + 1 + i / 10, end=T0 + i * 10 + 5 + i / 10, out=100)
    call(db, T0 + 100, first=T0 + 130, end=T0 + 135)  # retried (failed attempt below): TTFC includes it
    assert record(db, 'api_request_error', {'api_request_id': f'r{N[0]}', 'session_id': 's', 'started_at': T0 + 100,
                                            'ended_at': T0 + 120, 'model': 'm1', 'provider': 'p', 'status_code': 503,
                                            'retry_count': 1})
    call(db, T0 + 200, first=None)  # not streamed
    call(db, T0 + 300)  # timing not recorded
    call(db, T0 + 400, first=T0 + 399)  # first chunk before start: invalid
    call(db, T0 + 500, first=T0 + 501, end=T0 + 501.05)  # too short to measure throughput
    assert record(db, 'post_api_request', {'api_request_id': 'f1', 'session_id': 's', 'started_at': T0 + 600,
                                           'ended_at': T0 + 601, 'model': 'm1', 'provider': 'p', 'first_chunk_at': T0 + 600.2,
                                           'usage': {'input_tokens': 10}})  # output unknown
    assert record(db, 'api_request_error', {'api_request_id': 'e1', 'session_id': 's', 'started_at': T0 + 700,
                                            'ended_at': T0 + 701, 'model': 'm1', 'provider': 'p', 'status_code': 429})
    d = latency.report(sources.load_latency_rows(db.parent.parent), {})
    g = d['groups'][0]
    assert g['group'] == 'm1' and g['calls'] == 12  # success rows; the failed attempt is counted apart
    assert g['timing'] == dict(ok=8, retried=1, not_recorded=1, not_streamed=1, invalid=1)
    # ok TTFCs 0.2, 1.0 (too short), 1.0..1.5: nearest-rank p50 of 8 = 4th = 1.1; the retried 30 s never enters
    assert g['ttfc_s']['n'] == 8 and g['ttfc_s']['p50'] == 1.1 and g['ttfc_s']['p95'] == 1.5
    assert g['retried_ttfc_s'] == {'n': 1, 'p50': 30.0}
    tp = g['output_tokens_per_s']
    assert tp['n'] == 6 and tp['p50'] == 25.0 and tp['too_short'] == 1 and tp['output_unknown'] == 1
    assert g['failed_attempts'] == dict(attempts=2, rate_limited=1, server_error=1, other=0)
    assert g['small_sample'] is True
    assert g['weighted_per_call'] is not None and g['weighted_unknown_calls'] == 1  # the output-unknown call


def test_prompt_and_cache_buckets(tmp_path):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    call(db, T0, first=T0 + 1, inp=1000, read=900)  # <8K warm
    call(db, T0 + 10, first=T0 + 12, inp=50_000, read=0)  # 32K-128K cold
    g = latency.report(sources.load_latency_rows(db.parent.parent), {})['groups'][0]
    assert [(b['prompt'], b['cache'], b['p50']) for b in g['ttfc_by_prompt']] == [('<8K', 'warm', 1.0),
                                                                                  ('32K-128K', 'cold', 2.0)]


def test_group_by_provider_and_profile_and_bad_group(tmp_path):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    call(db, T0, first=T0 + 1)
    loaded = sources.load_latency_rows(db.parent.parent)
    assert latency.report(loaded, {}, by='provider')['groups'][0]['group'] == 'p'
    assert latency.report(loaded, {}, by='profile')['groups'][0]['group'] == 'default'
    with pytest.raises(ValueError):
        latency.report(loaded, {}, by='session')


def test_cli_json_and_text(tmp_path, capsys):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    import time
    now = time.time()
    for i in range(7):
        call(db, now - 3600 + i, first=now - 3600 + i + 0.5, end=now - 3600 + i + 2.5)
    assert main(['latency', '--home', str(home), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['by'] == 'model' and d['groups'][0]['ttfc_s']['p50'] == 0.5 and d['groups'][0]['ttfc_s']['p50_ci95']
    assert main(['latency', '--home', str(home), '--by', 'provider']) == 0
    text = capsys.readouterr().out
    assert 'TTFC p50 0.50s' in text and 'small sample' in text and 'client-side' in text
    assert not math.isnan(d['groups'][0]['output_tokens_per_s']['p50'])


def test_retry_count_alone_also_marks_retried_and_other_sessions_do_not(tmp_path):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    call(db, T0, first=T0 + 9, end=T0 + 12, retry=1)  # a payload that does carry a retry count
    call(db, T0 + 10, first=T0 + 11)
    rid = f'r{N[0]}'
    assert record(db, 'api_request_error', {'api_request_id': rid, 'session_id': 'other', 'started_at': T0 + 10,
                                            'ended_at': T0 + 10.5, 'model': 'm1', 'status_code': 500})
    g = latency.report(sources.load_latency_rows(db.parent.parent), {})['groups'][0]
    assert g['timing']['retried'] == 1 and g['timing']['ok'] == 1 and g['ttfc_s']['p50'] == 1.0


def test_retried_calls_stay_out_of_duration_and_idless_failures_mark_nothing(tmp_path):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    db.parent.mkdir(parents=True)
    call(db, T0, first=T0 + 1, end=T0 + 3)
    call(db, T0 + 10, first=T0 + 40, end=T0 + 45)  # retried below: 35 s total must not enter duration_s
    assert record(db, 'api_request_error', {'api_request_id': f'r{N[0]}', 'session_id': 's', 'started_at': T0 + 10,
                                            'ended_at': T0 + 30, 'model': 'm1', 'status_code': 500})
    loaded = sources.load_latency_rows(db.parent.parent)
    g = latency.report(loaded, {})['groups'][0]
    assert g['duration_s'] == {'n': 1, 'p50': 3.0, 'p95': 3.0}
    for r in loaded:  # rows whose request id is unknown: a failure must not mark every id-less success retried
        r['request_id'] = None
    g = latency.report(loaded, {})['groups'][0]
    assert g['timing']['retried'] == 0 and g['timing']['ok'] == 2


def test_render_prints_sample_sizes_beside_rates():
    d = latency.report([dict(outcome='success', started_at=T0, ended_at=T0 + 5, first_chunk_at=T0 + 1, timed=1,
                             request_id='a', session_id='s', model='m', provider='p', profile='default',
                             input_tokens=10, output_tokens=100, cached_input_tokens=0, cache_write_tokens=0,
                             reasoning_tokens=0, retry_count=0)], {})
    line = latency.render(d).splitlines()[2]
    assert 'out/s p50 25 p10 25 (n 1)' in line and 'weighted/call' in line and line.rstrip().endswith('(n 1)')


def test_failing_timing_sweep_never_blocks_pruning(tmp_path, monkeypatch):
    from tokenscope import observer as obs_mod
    calls = []

    def boom(db):
        calls.append('sweep')
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(obs_mod, 'sweep_timing', boom)
    real = obs_mod.maintain
    monkeypatch.setattr(obs_mod, 'maintain', lambda *a: calls.append('maintain') or real(*a))
    obs = Observer(tmp_path / 'ledger.sqlite3')
    obs.callback('post_api_request')(api_request_id='x', session_id='s', started_at=T0, ended_at=T0 + 1)
    assert obs.close(timeout=15)
    assert calls.count('sweep') == 1 and 'maintain' in calls  # tried once, and housekeeping still ran
