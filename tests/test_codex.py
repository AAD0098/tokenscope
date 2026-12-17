import hashlib
import json
import os
import sqlite3
import time

import pytest

from tokenscope import codex, sdk
from tokenscope.cli import main

SECRET = 'SECRETMARKER-4711'
THREAD = 'thread-aaaa'
T0 = time.time() - 3600


def iso(offset):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(T0 + offset))


def line(kind, payload, at=0):
    return {'timestamp': iso(at), 'type': kind, 'payload': payload}


def meta(source='exec', **kw):
    return line('session_meta', {'id': THREAD, 'session_id': THREAD, 'cwd': f'C:/Users/{SECRET}', 'source': source,
                                 'model_provider': 'openai', 'base_instructions': {'text': SECRET},
                                 'creator_account_id': SECRET, 'creator_user_id': SECRET, **kw})


def ctx(model='gpt-x', turn='turn-1'):
    return line('turn_context', {'turn_id': turn, 'model': model, 'cwd': SECRET})


def use(i, rid, inp=100, cached=60, out=10, reasoning=4, write=0, model=None):
    u = {'input_tokens': inp, 'cached_input_tokens': cached, 'output_tokens': out, 'reasoning_output_tokens': reasoning,
         'total_tokens': inp + out}
    if write is not None:
        u['cache_write_input_tokens'] = write
    p = {'thread_id': THREAD, 'turn_id': 'turn-1', 'session_id': THREAD, 'response_id': rid, 'usage': u}
    return line('token_usage_record', {**p, **({'model': model} if model else {})}, i)


def count(i, total, last=(100, 60, 10, 4), limits=None):
    a = {'input_tokens': last[0], 'cached_input_tokens': last[1], 'output_tokens': last[2],
         'reasoning_output_tokens': last[3], 'total_tokens': last[0] + last[2]}
    info = {'total_token_usage': {**a, 'total_tokens': total}, 'last_token_usage': a}
    return line('event_msg', {'type': 'token_count', 'info': info, 'rate_limits': limits}, i)


def write(root, lines, name='rollout-1.jsonl', sub='sessions/2026/12/17', old=True):
    d = root / sub
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text('\n'.join(l if isinstance(l, str) else json.dumps(l) for l in lines) + '\n', encoding='utf-8')
    if old:
        os.utime(f, (T0, T0))
    return f


def rows(home):
    with sqlite3.connect(sdk.ledger_path(home, 'codex')) as db:
        return db.execute('SELECT event_id, model, provider, session_id, turn_id, input_tokens, cached_input_tokens, '
                          'cache_write_tokens, output_tokens, reasoning_tokens, kind FROM requests').fetchall()


def test_usage_record_mapping_and_idempotent(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx('gpt-ctx'), use(1, 'r1', model='gpt-rec'), use(2, 'r2'), use(3, 'r2')])
    out = codex.ingest(cdir, home)
    assert (out['calls'], out['written'], out['duplicates']) == (2, 2, 0)
    got = {r[1]: r for r in rows(home)}
    r = got['gpt-rec']
    assert r[2:] == ('openai', THREAD, 'turn-1', 100, 60, 0, 10, 4, 'main')
    assert 'gpt-ctx' in got  # model falls back to the latest turn_context
    out = codex.ingest(cdir, home, full=True)
    assert (out['written'], out['duplicates']) == (0, 2)


def test_cache_write_absent_is_none(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), use(1, 'r1', write=None)])
    codex.ingest(cdir, home)
    assert rows(home)[0][7] is None


def test_token_count_fallback_dedupes_duplicates(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), line('event_msg', {'type': 'token_count', 'info': None}, 0),
                 count(1, 110), count(2, 110), count(3, 240, (120, 90, 10, 0))])
    assert codex.ingest(cdir, home)['calls'] == 2
    assert sorted(r[5] for r in rows(home)) == [100, 120]


def test_both_sources_count_usage_record_only(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), use(1, 'r1'), count(1, 110), use(2, 'r2'), count(2, 220)])
    assert codex.ingest(cdir, home)['calls'] == 2


def test_invalid_corrupt_and_oversize_lines(tmp_path, monkeypatch):
    monkeypatch.setattr('tokenscope.claudecode.MAX_LINE', 400)
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    big = json.dumps(line('token_usage_record', {'pad': 'x' * 1000}))
    write(cdir, [meta(), ctx(), use(1, 'r1', inp=5, cached=9), '{"type": "token_usage_record", broken', big,
                 use(2, 'r2')])
    out = codex.ingest(cdir, home)
    assert out['calls'] == 1
    assert out['skipped'] == {'corrupt_line': 1, 'oversize_line': 1, 'rejected_invalid': 1}


def test_symlink_skipped(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    real = write(tmp_path / 'elsewhere', [meta(), ctx(), use(1, 'r1')])
    d = cdir / 'sessions'
    d.mkdir(parents=True)
    try:
        os.symlink(real, d / 'rollout-link.jsonl')
    except (OSError, NotImplementedError):
        pytest.skip('symlinks unavailable')
    out = codex.ingest(cdir, home)
    assert out['calls'] == 0 and out['skipped'] == {'link': 1}


def test_checkpoint_skips_then_rereads_grown_file(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    f = write(cdir, [meta(), ctx(), use(1, 'r1')])
    assert codex.ingest(cdir, home)['written'] == 1
    again = codex.ingest(cdir, home)
    assert (again['calls'], again['unchanged_files']) == (0, 1)
    with open(f, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(use(2, 'r2')) + '\n')
    grown = codex.ingest(cdir, home)
    assert (grown['calls'], grown['written'], grown['duplicates']) == (2, 1, 1)
    assert codex.ingest(cdir, home, full=True)['calls'] == 2
    key = codex._key(f, cdir)
    assert key in json.loads(codex._checkpoint_path(home).read_text()) and str(f) not in codex._checkpoint_path(home).read_text()


def test_dry_run_writes_nothing_and_no_checkpoint(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), use(1, 'r1')])
    assert codex.ingest(cdir, home, dry_run=True)['calls'] == 1
    assert not codex._checkpoint_path(home).exists() and not sdk.ledger_path(home, 'codex').exists()


def test_since_filters_and_skips_checkpoint(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), use(-86400 * 5, 'old'), use(1, 'new')])
    out = codex.ingest(cdir, home, since_days=1)
    assert (out['calls'], out['skipped']) == (1, {'before_since': 1})
    assert not codex._checkpoint_path(home).exists()  # a cut-off run must not hide the old calls from the next one


def test_subagent_and_failed_turns_stats(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    done = {'type': 'task_complete', 'turn_id': 't', 'error': {'message': SECRET, 'codex_error_info': 'usage_limit_exceeded'}}
    write(cdir, [meta(source={'subagent': {'parent': SECRET}}), ctx(), use(1, 'r1'),
                 line('event_msg', done), line('event_msg', {**done, 'error': {'message': 'x'}}),
                 line('event_msg', {'type': 'task_complete', 'turn_id': 't', 'error': None})])
    out = codex.ingest(cdir, home)
    assert (out['subagent_threads'], out['failed_turns'], out['usage_limit_turns'], out['calls']) == (1, 2, 1, 1)
    assert len(rows(home)) == 1 and rows(home)[0][10] == 'main'


def test_zst_unsupported_is_counted(tmp_path, monkeypatch):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    arch = cdir / 'archived_sessions'
    arch.mkdir(parents=True)
    (arch / 'rollout-1.jsonl.zst').write_bytes(b'not zstd')
    monkeypatch.setattr(codex, 'zstd', None)
    out = codex.ingest(cdir, home)
    assert out['files'] == 1 and out['skipped'] == {'zst_unsupported': 1}


def test_zst_archive_read_when_supported(tmp_path):
    zstd = pytest.importorskip('compression.zstd')
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    arch = cdir / 'archived_sessions'
    arch.mkdir(parents=True)
    body = '\n'.join(json.dumps(x) for x in (meta(), ctx(), use(1, 'r1'))) + '\n'
    (arch / 'rollout-1.jsonl.zst').write_bytes(zstd.compress(body.encode()))
    (arch / 'rollout-bad.jsonl.zst').write_bytes(b'garbage')
    out = codex.ingest(cdir, home)
    assert out['calls'] == 1 and out['skipped'] == {'unreadable_file': 1}


def test_load_limits_newest_and_stale(tmp_path):
    cdir = tmp_path / 'c'
    lim = lambda pct, reset: {'plan_type': 'plus', 'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': reset},  # noqa: E731
                              'secondary': {'used_percent': 9, 'window_minutes': 10080, 'resets_at': int(time.time()) + 999}}
    write(cdir, [meta(), count(1, 110, limits=lim(10, 5))], name='a.jsonl')
    write(cdir, [meta(), count(2, 110, limits=lim(31, int(time.time()) + 600)), count(1, 220, limits=lim(20, 5))],
          name='b.jsonl')
    got = codex.load_limits(cdir)
    five, week = got['windows']
    assert (five['window'], five['used_percent'], five['stale'], week['window'], got['plan_type']) == ('5h', 31, False, 'weekly', 'plus')
    assert five['source'] == 'reported by Codex'
    write(cdir, [meta(), count(3, 330, limits=lim(50, 5))], name='c.jsonl')
    assert codex.load_limits(cdir)['windows'][0]['stale'] is True
    assert codex.load_limits(tmp_path / 'none') is None


def test_cli_and_privacy(tmp_path, capsys, monkeypatch):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    msg = line('response_item', {'type': 'message', 'content': [{'text': SECRET}]})
    lim = {'plan_type': 'plus', 'primary': {'used_percent': 31, 'window_minutes': 300, 'resets_at': int(time.time()) + 600}}
    write(cdir, [meta(), ctx(), msg, use(1, 'r1'), count(2, 110, limits=lim)])
    monkeypatch.setenv('CODEX_HOME', str(cdir))
    assert main(['ingest', 'codex', '--home', str(home)]) == 0
    text = capsys.readouterr().out
    assert 'calls 1, written 1' in text and '5h 31% used' in text and 'not TokenScope measurements' in text
    assert main(['ingest', 'codex', '--home', str(home), '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['calls'] == 0 and data['unchanged_files'] == 1 and data['limits']['windows'][0]['window'] == '5h'
    assert main(['ingest', 'codex', '--home', str(home), '--full', '--json']) == 0
    text += capsys.readouterr().out
    assert SECRET not in text
    for f in home.rglob('*'):
        if f.is_file():
            assert SECRET.encode() not in f.read_bytes(), f


def test_prefilter_counts_only_kept_corrupt_lines(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), '{"type": "response_item", broken', '{"type": "token_usage_record", broken', use(1, 'r1')])
    assert codex.ingest(cdir, home)['skipped'] == {'corrupt_line': 1}


def test_bad_resets_at_and_used_percent(tmp_path):
    cdir = tmp_path / 'c'
    rl = {'plan_type': 'plus', 'primary': {'used_percent': 5, 'window_minutes': 300, 'resets_at': 1e20},
          'secondary': {'used_percent': 7, 'window_minutes': 10080, 'resets_at': '2026'}}
    write(cdir, [meta(), count(1, 110, limits=rl)])
    got = codex.load_limits(cdir)
    assert [(w['used_percent'], w['resets_at'], w['stale']) for w in got['windows']] == [(5, None, False), (7, None, False)]
    for bad in (float('nan'), float('inf'), True):
        rl = {'primary': {'used_percent': bad}, 'secondary': {'used_percent': 3}}
        write(cdir, [meta(), count(2, 110, limits=rl)], name='z.jsonl')
        os.utime(cdir / 'sessions/2026/12/17/z.jsonl', (T0 + 5, T0 + 5))
        assert [w['used_percent'] for w in codex.load_limits(cdir)['windows']] == [3]


def test_plan_type_sanitised(tmp_path):
    cdir = tmp_path / 'c'
    rl = {'plan_type': '\x1b]52;c;QUJD\x07', 'primary': {'used_percent': 1}}
    write(cdir, [meta(), count(1, 110, limits=rl)])
    assert codex.load_limits(cdir)['plan_type'] is None


def test_mixed_file_token_count_before_first_record(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), count(1, 110), count(2, 240, (120, 90, 10, 0)), use(5, 'r1', inp=7, cached=1), count(5, 360),
                 use(6, 'r2', inp=8, cached=1), count(6, 480)])
    assert codex.ingest(cdir, home)['calls'] == 4
    assert sorted(r[5] for r in rows(home)) == [7, 8, 100, 120]


def test_load_limits_stops_at_newest_file_with_limits(tmp_path):
    cdir = tmp_path / 'c'
    lim = {'primary': {'used_percent': 11, 'window_minutes': 300}}
    old = write(cdir, [meta(), count(1, 110, limits={'primary': {'used_percent': 99}})], name='old.jsonl')
    write(cdir, [meta(), count(2, 110, limits=lim)], name='new.jsonl')
    os.utime(old, (T0 - 100, T0 - 100))
    assert codex.load_limits(cdir)['windows'][0]['used_percent'] == 11


def test_forked_and_archived_copies_dedupe(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    body = [meta(), ctx(), use(1, 'r1'), use(2, 'r2')]
    write(cdir, body, name='a.jsonl')
    write(cdir, body + [use(3, 'r3')], name='fork.jsonl', sub='sessions/2026/12/18')
    write(cdir, body, name='arch.jsonl', sub='archived_sessions')
    out = codex.ingest(cdir, home)
    assert (out['calls'], out['written']) == (3, 3) and len(rows(home)) == 3


def test_since_with_existing_checkpoint(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    f = write(cdir, [meta(), ctx(), use(-86400 * 5, 'old')])
    assert codex.ingest(cdir, home)['written'] == 1
    before = codex._checkpoint_path(home).read_text()
    with open(f, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(use(1, 'new')) + '\n')
    out = codex.ingest(cdir, home, since_days=1)
    assert (out['calls'], out['written']) == (1, 1)
    assert codex._checkpoint_path(home).read_text() == before  # not advanced by a cut-off run
    assert codex.ingest(cdir, home)['calls'] == 2


def test_old_format_checkpoint_ignored(tmp_path):
    cdir, home = tmp_path / 'c', tmp_path / 'h'
    write(cdir, [meta(), ctx(), use(1, 'r1')])
    codex._checkpoint_path(home).parent.mkdir(parents=True)
    codex._checkpoint_path(home).write_text('{"abc": 1, "def": {"size": 1}}')
    assert codex.ingest(cdir, home)['written'] == 1

def test_resets_at_past_year_3000_is_absent(tmp_path):
    cdir = tmp_path / 'c'
    rl = {'primary': {'used_percent': 5, 'window_minutes': 300, 'resets_at': 1e11}}  # Windows gmtime raises here
    write(cdir, [meta(), count(1, 110, limits=rl)])
    assert codex.load_limits(cdir)['windows'][0]['resets_at'] is None
    assert codex._iso(1e30) is None


def test_checkpoint_key_never_hashes_an_absolute_path(tmp_path):
    root, outside = tmp_path / 'c', tmp_path / 'elsewhere' / 'rollout-x.jsonl'
    assert codex._key(root / 'sessions' / 'a.jsonl', root) == hashlib.sha256(b'sessions/a.jsonl').hexdigest()
    assert codex._key(outside, root) == hashlib.sha256(b'rollout-x.jsonl').hexdigest()
