import json
import os
import sys
import threading
import time

import pytest

from tokenscope import outcomes
from tokenscope.cli import main
from tokenscope.core import record
from tokenscope.diagnose import DEFAULT_WEIGHTS

NOW = 1_800_000_000.0
U = 1000 * DEFAULT_WEIGHTS['output']


def call(db, n, sid, model, start=NOW, out=1000, usage_known=True):
    usage = {'input_tokens': 0, 'cache_read_tokens': 0, 'cache_write_tokens': 0, 'output_tokens': out, 'prompt_tokens': 0}
    if not usage_known:
        usage = {}
    assert record(db, 'post_api_request', {'api_request_id': f'r{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': start + 1, 'usage': usage, 'provider': 'p', 'model': model})


@pytest.fixture
def home(tmp_path):
    h = tmp_path / 'hermes'
    db = h / 'tokenscope' / 'ledger.sqlite3'
    call(db, 1, 's1', 'big', NOW + 10)
    call(db, 2, 's2', 'small', NOW + 20)
    call(db, 3, 's3', 'big', NOW + 30)
    call(db, 4, 's3', 'small', NOW + 31)  # s3: 50/50 -> mixed
    call(db, 5, 's4', 'small', NOW + 40, usage_known=False)  # unknown usage only
    return h


def out_file(home):
    return home / 'tokenscope' / 'outcomes.jsonl'


def rec(capsys, home, *args):
    code = main(['outcome', 'record', '--home', str(home), *args])
    return code, capsys.readouterr().err


def report(capsys, *args):
    code = main(['outcomes', '--json', *map(str, args)])
    cap = capsys.readouterr()
    return code, (json.loads(cap.out) if cap.out.strip() else None), cap.err


def write_results(tmp_path, rows):
    f = tmp_path / 'r.jsonl'
    f.write_text('\n'.join(json.dumps(o) for o in rows))
    return f


def test_record_happy_path_and_store_read(home, capsys):
    assert rec(capsys, home, '--id', 't1', '--passed', '--session', 's1', '--score', '0.5', '--kind', 'review',
               '--label', 'repo=x')[0] == 0
    assert rec(capsys, home, '--id', 't2', '--failed', '--session', 's2')[0] == 0
    line = json.loads(out_file(home).read_text().splitlines()[0])
    assert {k: line[k] for k in ('id', 'passed', 'session_id', 'score', 'kind', 'labels')} == dict(
        id='t1', passed=True, session_id='s1', score=0.5, kind='review', labels={'repo': 'x'})
    assert line['recorded_at'].endswith('Z')
    code, d, _ = report(capsys, '--home', home)
    assert code == 0 and d['tasks'] == 2 and d['passed'] == 1 and d['joined'] == 2
    assert d['scored_tasks'] == 1 and d['weighted_per_quality_point'] == round(U / 0.5, 2)


@pytest.mark.parametrize('args', [
    ['--id', 'a b', '--passed'], ['--id', 'x', '--passed', '--score', '1.5'], ['--id', 'x', '--passed', '--score', 'nan'],
    ['--id', 'x', '--passed', '--score', 'abc'], ['--id', 'x', '--passed', '--kind', 'vibes'],
    ['--id', 'x', '--passed', '--label', 'novalue'], ['--id', 'x', '--passed', '--label', 'k=two words'],
    ['--id', 'x', '--passed', '--label', 'bad key=v'], ['--id', 'x', '--passed', '--start', '1'],
    ['--id', 'x', '--passed', '--start', '5', '--end', '1'], ['--id', 'x', '--passed', '--start', 'zz', '--end', '1'],
    ['--id', 'x', '--passed', '--session', 's', '--start', '1', '--end', '2'],
    ['--id', 'x', '--passed'] + [a for i in range(17) for a in ('--label', f'k{i}=v')]])
def test_record_validation_errors_exit_3(home, capsys, args):
    code, err = rec(capsys, home, *args)
    assert code == 3 and err.startswith('tokenscope outcome:')
    assert not out_file(home).exists()


def test_record_duplicate_and_replace(home, capsys):
    assert rec(capsys, home, '--id', 'd', '--passed')[0] == 0
    assert rec(capsys, home, '--id', 'e', '--passed')[0] == 0
    code, err = rec(capsys, home, '--id', 'd', '--failed')
    assert code == 2 and '--replace' in err
    assert rec(capsys, home, '--id', 'd', '--failed', '--replace')[0] == 0
    rows = [json.loads(x) for x in out_file(home).read_text().splitlines()]
    assert [(r['id'], r['passed']) for r in rows] == [('e', True), ('d', False)]


def test_outcomes_without_store_or_empty_exits_3(home, capsys):
    code, _, err = report(capsys, '--home', home)
    assert code == 3 and 'no outcome store' in err
    out_file(home).write_text('')
    assert report(capsys, '--home', home)[0] == 3


def test_since_filters_store_by_recorded_at(home, capsys):
    out_file(home).write_text('\n'.join(json.dumps(o) for o in [
        {'id': 'old', 'passed': True, 'session_id': 's1', 'recorded_at': '2000-01-01T00:00:00Z'},
        {'id': 'new', 'passed': True, 'session_id': 's2', 'recorded_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())},
        {'id': 'fut', 'passed': True, 'session_id': 's3', 'recorded_at': '2999-01-01T00:00:00Z'}]))
    assert report(capsys, '--home', home)[1]['tasks'] == 3
    d = report(capsys, '--home', home, '--since', '7')[1]
    assert d['tasks'] == 1 and d['future_recorded_at'] == 1  # future rows are counted, not silently included
    assert report(capsys, '--home', home, '--since', '7', '--results', out_file(home))[0] == 3


def run_cmd(home, code_text, *extra):
    return main(['outcome', 'run', '--home', str(home), *extra, '--', sys.executable, '-c', code_text])


def test_run_passthrough_and_records(home):
    assert run_cmd(home, 'pass', '--id', 'ok') == 0
    assert run_cmd(home, 'import sys; sys.exit(7)', '--id', 'bad') == 7
    assert run_cmd(home, 'print(1)', '--label', 'a=b') == 0
    rows = {r['id']: r for r in map(json.loads, out_file(home).read_text().splitlines())}
    assert rows['ok']['passed'] is True and rows['bad']['passed'] is False
    assert rows['ok']['kind'] == 'exit' and rows['ok']['started_at'] <= rows['ok']['ended_at']
    auto = [r for i, r in rows.items() if i.startswith('run-')]
    assert len(auto) == 1 and auto[0]['labels'] == {'a': 'b'}


def test_run_missing_command_is_127_and_failed(home):
    assert main(['outcome', 'run', '--home', str(home), '--id', 'nf', '--', 'no-such-binary-tokenscope']) == 127
    assert json.loads(out_file(home).read_text())['passed'] is False
    assert run_cmd(home, 'pass', '--kind', 'bogus') == 3  # validated before anything runs


def test_scores_jsonl_and_promptfoo(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'score': 0.75, 'kind': 'eval', 'labels': {'k': 'v'}}])
    assert outcomes.parse_jsonl(f.read_text())[0]['score'] == 0.75
    for bad in ({'score': 2}, {'score': True}, {'score': 'x'}, {'kind': 'z'}, {'labels': {'k': 'a b'}}, {'labels': []}):
        g = write_results(tmp_path, [dict(id='a', passed=True, session_id='s1', **bad)])
        code, d, _ = report(capsys, '--results', g, '--home', home)  # --results: ignored and counted
        assert code == 0 and sum(d['ignored_fields'].values()) == 1 and d['scored_tasks'] == 0
        out_file(home).write_text(g.read_text())  # the store stays strict
        code, _, err = report(capsys, '--home', home)
        assert code == 3 and 'line 1' in err
    pf = tmp_path / 'p.json'
    pf.write_text(json.dumps({'results': [
        {'success': True, 'score': 0.5, 'metadata': {'hermes_session_id': 's1'}},
        {'success': True, 'score': 3.0, 'metadata': {'hermes_session_id': 's2'}},
        {'success': False, 'metadata': {'hermes_session_id': 's3'}}]}))
    code, d, _ = report(capsys, '--results', pf, '--home', home)
    assert code == 0 and d['score_out_of_range'] == 1 and d['scored_tasks'] == 1


def test_quality_point_metric_and_undefined(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1', 'score': 0.5},
                                 {'id': 'b', 'passed': False, 'session_id': 's2', 'score': 0.25},
                                 {'id': 'c', 'passed': True, 'session_id': 's3'}])  # unscored: out of the numerator too
    d = report(capsys, '--results', f, '--home', home)[1]
    assert d['scored_tasks'] == 2 and d['weighted_per_quality_point'] == round(2 * U / 0.75, 2)
    assert d['weighted_per_quality_point_ci95'] is not None
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1'}])
    d = report(capsys, '--results', f, '--home', home)[1]
    assert d['weighted_per_quality_point'] is None and d['weighted_per_quality_point_text'] == 'undefined: no scored tasks'
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1', 'score': 0}])
    d = report(capsys, '--results', f, '--home', home)[1]
    assert d['weighted_per_quality_point'] is None and d['weighted_per_quality_point_text'] == 'undefined: scores sum to 0'


def test_small_sample_flag_and_warning(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1'}])
    assert report(capsys, '--results', f, '--home', home)[1]['small_sample'] is True and outcomes.MIN_RELIABLE_N == 30
    main(['outcomes', '--results', str(f), '--home', str(home)])
    assert 'WARNING small sample' in capsys.readouterr().out
    big = [dict(id=f'k{i}', passed=True, session_id='s1') for i in range(30)]
    assert report(capsys, '--results', write_results(tmp_path, big), '--home', home)[1]['small_sample'] is False


def groups(d):
    return {g['group']: g for g in d['group_by']['groups']}


def test_group_by_model_mixed_unjoined_and_unknown(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1'},
                                 {'id': 'b', 'passed': False, 'session_id': 's2'},
                                 {'id': 'c', 'passed': True, 'session_id': 's3'},
                                 {'id': 'u', 'passed': True, 'session_id': 's4'},  # usage unknown
                                 {'id': 'n', 'passed': True}])
    g = groups(report(capsys, '--results', f, '--home', home, '--group-by', 'model')[1])
    assert set(g) == {'big', 'small', 'mixed', 'unjoined', 'unknown usage'}
    assert g['big']['weighted_per_success'] == U and g['big']['joined_successes'] == 1
    assert g['small']['joined_successes'] == 0 and g['small']['weighted_per_success'] is None  # undefined, not 0
    assert g['mixed']['tasks'] == 1 and g['mixed']['joined'] == 1
    assert g['unjoined']['tasks'] == 1 and g['unjoined']['joined'] == 0 and g['unjoined']['weighted_per_success'] is None
    assert g['unknown usage']['tasks'] == 1 and g['unknown usage']['unknown_usage'] == 1 and g['unknown usage']['unjoined'] == 0
    assert report(capsys, '--results', f, '--home', home, '--group-by', 'model')[1]['group_by']['mixed_share_threshold'] == 0.8
    main(['outcomes', '--results', str(f), '--home', str(home), '--group-by', 'model'])
    out = capsys.readouterr().out
    assert 'grouped by model' in out and '  big: tasks 1' in out and '  unjoined: tasks 1' in out


def test_group_by_profile_kind_label(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1', 'kind': 'review', 'labels': {'team': 'x'}},
                                 {'id': 'b', 'passed': True, 'session_id': 's2', 'labels': {'team': 'y'}},
                                 {'id': 'c', 'passed': False, 'session_id': 's3', 'kind': 'review'}])
    g = groups(report(capsys, '--results', f, '--home', home, '--group-by', 'profile')[1])
    assert len(g) == 1 and 'mixed' not in g
    g = groups(report(capsys, '--results', f, '--home', home, '--group-by', 'kind')[1])
    assert set(g) == {'review', 'unspecified'} and g['review']['tasks'] == 2 and g['review']['pass_rate'] == 0.5
    g = groups(report(capsys, '--results', f, '--home', home, '--group-by', 'label:team')[1])
    assert set(g) == {'x', 'y', '(none)'}
    with pytest.raises(SystemExit):
        main(['outcomes', '--results', str(f), '--home', str(home), '--group-by', 'label:a b'])


def test_group_by_kind_counts_unjoined_tasks_in_their_group(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1', 'kind': 'review', 'labels': {'t': 'x'}},
                                 {'id': 'b', 'passed': False, 'kind': 'review', 'labels': {'t': 'x'}},  # unjoined
                                 {'id': 'c', 'passed': True, 'session_id': 's4', 'kind': 'review', 'labels': {'t': 'x'}}])  # unknown usage
    for by in ('kind', 'label:t'):
        g = groups(report(capsys, '--results', f, '--home', home, '--group-by', by)[1])
        r = g.get('review') or g['x']
        assert (r['tasks'], r['joined'], r['unjoined'], r['unknown_usage']) == (3, 1, 1, 1)
        assert r['pass_rate'] == round(2 / 3, 4) and r['joined_successes'] == 1 and r['weighted_per_success'] == U
        assert 'unjoined' not in g


def test_legacy_results_file_is_not_rejected(home, tmp_path, capsys):
    f = write_results(tmp_path, [{'id': 'a', 'passed': True, 'session_id': 's1', 'score': 5, 'kind': 'unit', 'labels': ['x'],
                                  'recorded_at': 'last tuesday'}, {'id': 'b', 'passed': True, 'session_id': 's2'}])
    code, d, _ = report(capsys, '--results', f, '--home', home)
    assert code == 0 and d['tasks'] == 2 and d['ignored_fields'] == dict(score=1, kind=1, labels=1, recorded_at=1)


def test_run_existing_id_exits_2_before_running(home, tmp_path):
    assert run_cmd(home, 'pass', '--id', 'x') == 0
    marker = tmp_path / 'ran'
    assert run_cmd(home, f'open({str(marker)!r}, "w")', '--id', 'x') == 2 and not marker.exists()
    assert run_cmd(home, f'open({str(marker)!r}, "w")', '--id', 'x', '--replace') == 0 and marker.exists()


def test_concurrent_writers_never_duplicate_an_id(home):
    codes = []

    def w():
        try:
            outcomes.record_outcome(home, 'same', True)
            codes.append('ok')
        except FileExistsError:
            codes.append('dup')
    ts = [threading.Thread(target=w) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(codes) == ['dup'] * 7 + ['ok'] and len(out_file(home).read_text().splitlines()) == 1


def test_lock_timeout_is_exit_3(home, capsys, monkeypatch):
    monkeypatch.setattr(outcomes, 'LOCK_WAIT', 0.2)
    outcomes._prepare(outcomes.store_path(home))
    with outcomes._locked(outcomes.store_path(home)):
        code, err = rec(capsys, home, '--id', 'x', '--passed')
    assert code == 3 and 'locked' in err
    assert rec(capsys, home, '--id', 'x', '--passed')[0] == 0


def test_store_reader_keeps_last_duplicate(home, capsys):
    out_file(home).write_text('\n'.join(json.dumps(o) for o in [
        {'id': 'd', 'passed': False, 'session_id': 's1'}, {'id': 'd', 'passed': True, 'session_id': 's1'},
        {'id': 'e', 'passed': True, 'session_id': 's2'}]))
    code, d, _ = report(capsys, '--home', home)
    assert code == 0 and d['tasks'] == 2 and d['passed'] == 2 and d['duplicates_ignored'] == 1


def test_batch_file_refused_on_windows(home, capsys, monkeypatch, tmp_path):
    bat = tmp_path / 'x.bat'
    bat.write_text('@echo hi')
    monkeypatch.setattr(outcomes, '_is_windows', lambda: True)
    monkeypatch.setattr(outcomes.shutil, 'which', lambda c: str(bat))
    assert main(['outcome', 'run', '--home', str(home), '--id', 'b', '--', 'x.bat']) == 3
    err = capsys.readouterr().err
    assert 'cmd /c' in err and 'tokenscope outcome:' in err and not out_file(home).exists()


def test_signals_map_to_shell_exit_codes(home, monkeypatch):
    def kb(_, **__):
        raise KeyboardInterrupt
    monkeypatch.setattr(outcomes.subprocess, 'call', kb)
    assert run_cmd(home, 'pass', '--id', 'k') == 130
    monkeypatch.setattr(outcomes.subprocess, 'call', lambda _, **__: -9)
    assert run_cmd(home, 'pass', '--id', 'sig') == 137
    rows = {r['id']: r for r in map(json.loads, out_file(home).read_text().splitlines())}
    assert rows['k']['passed'] is False and rows['sig']['passed'] is False


def test_store_dir_blocked_by_a_file_is_exit_3_not_duplicate(home, capsys):
    (home / 'tokenscope' / 'ledger.sqlite3').unlink()
    (home / 'tokenscope').rmdir()
    (home / 'tokenscope').write_text('x')
    code, err = rec(capsys, home, '--id', 'x', '--passed')
    assert code == 3 and 'already recorded' not in err


def test_torn_last_line_gets_a_newline_first(home, capsys):
    out_file(home).write_text('{"id":"torn","pas')
    assert rec(capsys, home, '--id', 'n', '--passed')[0] == 0
    lines = out_file(home).read_text().splitlines()
    assert lines[0] == '{"id":"torn","pas' and json.loads(lines[1])['id'] == 'n'


def test_deeply_nested_json_is_input_error(home, tmp_path, capsys):
    deep = '[' * 100_000
    f = tmp_path / 'deep.jsonl'
    f.write_text(deep)
    assert report(capsys, '--results', f, '--home', home)[0] == 3
    out_file(home).write_text(deep)
    assert report(capsys, '--home', home)[0] == 3
    f.write_text('{"results": ' + deep + '}')
    assert report(capsys, '--results', f, '--home', home, '--format', 'promptfoo')[0] == 3


def test_oversized_file_is_input_error(home, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(outcomes, 'MAX_BYTES', 10)
    f = write_results(tmp_path, [{'id': 'a', 'passed': True}])
    code, _, err = report(capsys, '--results', f, '--home', home)
    assert code == 3 and 'MiB' in err


def test_dominant_of_nothing_is_unknown_and_repeated_label_rejected(home, capsys):
    assert outcomes._dominant(dict(rowweights={}, rowmeta={}), 0) == 'unknown'
    assert rec(capsys, home, '--id', 'x', '--passed', '--label', 'a=1', '--label', 'a=2')[0] == 3


@pytest.mark.skipif(os.name == 'nt', reason='POSIX permissions')
def test_replace_keeps_private_mode(home, capsys):
    assert rec(capsys, home, '--id', 'p', '--passed')[0] == 0
    assert rec(capsys, home, '--id', 'p', '--failed', '--replace')[0] == 0
    assert out_file(home).stat().st_mode & 0o777 == 0o600


def test_torn_store_line_is_skipped_counted_and_dropped_on_replace(home, capsys):
    out_file(home).write_text('{"id":"torn","pas')
    assert rec(capsys, home, '--id', 'n', '--passed')[0] == 0
    code, d, _ = report(capsys, '--home', home)
    assert code == 0 and d['unreadable_lines'] == 1
    assert rec(capsys, home, '--id', 'n', '--failed', '--replace')[0] == 0
    assert [json.loads(x)['id'] for x in out_file(home).read_text().splitlines()] == ['n']


def test_run_child_never_sees_yolo_mode(home, monkeypatch):
    """Catalog rule 12: a Hermes started by `outcome run` still asks for approval."""
    monkeypatch.setenv('HERMES_YOLO_MODE', '1')
    assert run_cmd(home, 'import os, sys; sys.exit(0 if "HERMES_YOLO_MODE" not in os.environ else 1)', '--id', 'y') == 0
