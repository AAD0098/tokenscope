import json
import sys

import pytest

from tokenscope import evalharness as ev
from tokenscope import outcomes, sources
from tokenscope.cli import main
from tokenscope.core import record
from tokenscope.diagnose import DEFAULT_WEIGHTS

PY = sys.executable
SENTINEL = 'SENTINEL-9f3a'


def suite(tasks, **cfg):
    return {'suite': 's1', 'config': {'label': 'base', **cfg}, 'tasks': tasks}


def task(id_='t', code='pass', **kw):
    return {'id': id_, 'cmd': [PY, '-c', code], **kw}


def write(tmp_path, data, name='suite.json'):
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding='utf-8')
    return p


def cli(capsys, *args):
    code = main(['eval', *map(str, args)])
    out = capsys.readouterr()
    return code, out.out, out.err


def ledger_row(home, n, start, usage=True, out=1000):
    u = {'input_tokens': 0, 'cache_read_tokens': 0, 'cache_write_tokens': 0, 'output_tokens': out, 'prompt_tokens': 0}
    p = {'api_request_id': f'r{n}', 'session_id': 's', 'started_at': start, 'ended_at': start + 1, 'provider': 'p'}
    assert record(home / 'tokenscope' / 'ledger.sqlite3', 'post_api_request', dict(p, usage=u) if usage else p)


# ---- suite validation --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('bad', [
    [], {'suite': 's1', 'tasks': [task()]},
    {**suite([task()]), 'extra': 1},
    suite([]), suite([task(), task()]),
    suite([task(timeout_s=0)]), suite([task(repeats=0)]), suite([task(repeats=True)]),
    suite([task(llm='no')]), suite([task(bogus=1)]), suite([{'id': 't', 'cmd': []}]),
    suite([{'id': 'has space', 'cmd': ['x']}]),
    {'suite': 's1', 'config': {'label': 'a', 'x': 1}, 'tasks': [task()]},
    {'suite': 's1', 'config': {'label': 'a', 'env': {'K': 1}}, 'tasks': [task()]},
])
def test_validate_rejects_bad_shapes(bad):
    with pytest.raises(ev.SuiteError):
        ev.validate(bad)


def test_suite_hash_ignores_config_only():
    a, b = suite([task()]), suite([task()], env={'K': 'v'})
    b['config']['label'] = 'other'
    assert ev.suite_hash(a) == ev.suite_hash(b)
    assert ev.suite_hash(a) != ev.suite_hash(suite([task(code='x')]))


def test_bad_suite_file_exits_3(tmp_path, capsys):
    code, _, err = cli(capsys, 'run', write(tmp_path, {'nope': 1}), '--home', tmp_path / 'h')
    assert code == 3 and 'tokenscope eval' in err


# ---- run semantics -----------------------------------------------------------------------------------------------------

def run_manifest(tmp_path, capsys, tasks, **cfg):
    home = tmp_path / 'h'
    code, out, err = cli(capsys, 'run', write(tmp_path, suite(tasks, **cfg)), '--home', home, '--run-id', 'r1', '--json')
    assert code == 0, err
    return home, json.loads((home / 'tokenscope' / 'eval' / 'r1.json').read_text(encoding='utf-8'))


def test_pass_fail_timeout_check_semantics(tmp_path, capsys):
    tasks = [task('ok'), task('bad', 'raise SystemExit(3)'), task('slow', 'import time; time.sleep(30)', timeout_s=0.5),
             task('chk_ok', check=[PY, '-c', 'pass']), task('chk_bad', check=[PY, '-c', 'raise SystemExit(1)']),
             task('skip_check', 'raise SystemExit(1)', check=[PY, '-c', 'pass']),
             {'id': 'missing', 'cmd': ['no-such-binary-xyz']}, task('rep', repeats=2)]
    _, m = run_manifest(tmp_path, capsys, tasks)
    got = {(a['task'], a['attempt']): (a['passed'], a['reason']) for a in m['attempts']}
    assert got == {('ok', 1): (True, 'passed'), ('bad', 1): (False, 'cmd_failed'), ('slow', 1): (False, 'timeout'),
                   ('chk_ok', 1): (True, 'passed'), ('chk_bad', 1): (False, 'check_failed'),
                   ('skip_check', 1): (False, 'cmd_failed'), ('missing', 1): (False, 'cannot_run'),
                   ('rep', 1): (True, 'passed'), ('rep', 2): (True, 'passed')}
    skip = next(a for a in m['attempts'] if a['task'] == 'skip_check')
    assert skip['check_exit_code'] is None and skip['exit_code'] == 1


def test_outcomes_recorded_in_store_with_labels(tmp_path, capsys):
    home, _ = run_manifest(tmp_path, capsys, [task('ok'), task('bad', 'raise SystemExit(1)')])
    tasks, _ = outcomes.load_store(home)
    by = {t['id']: t for t in tasks}
    assert by['r1.ok.1']['passed'] and not by['r1.bad.1']['passed']
    assert by['r1.ok.1']['kind'] == 'eval'
    assert by['r1.ok.1']['labels'] == {'suite': 's1', 'run': 'r1', 'task': 'ok', 'attempt': '1', 'config': 'base'}
    assert by['r1.ok.1']['start'] is not None


def test_nothing_sensitive_is_persisted(tmp_path, capfd):
    code = f'import sys; print("{SENTINEL}-out"); print("{SENTINEL}-err", file=sys.stderr)'
    home = tmp_path / 'h'
    rc = main(['eval', 'run', str(write(tmp_path, suite([task('t', code)], env={'SECRET_KEY': SENTINEL}))), '--home', str(home),
               '--run-id', 'r1'])
    out = capfd.readouterr()  # fd level: sees what the child would have written to the real stdout/stderr
    assert rc == 0 and SENTINEL not in out.out + out.err
    m = json.loads((home / 'tokenscope' / 'eval' / 'r1.json').read_text(encoding='utf-8'))
    assert list(m['env']) == ['SECRET_KEY'] and len(m['env']['SECRET_KEY']) == 64
    for f in home.rglob('*'):
        if f.is_file():
            assert SENTINEL not in f.read_text(encoding='utf-8', errors='ignore'), f


def test_env_reaches_child_and_cwd_is_relative_to_suite(tmp_path, capsys):
    (tmp_path / 'sub').mkdir()
    code = 'import os, sys; sys.exit(0 if os.environ.get("EVAL_K") == "v" and os.path.basename(os.getcwd()) == "sub" else 1)'
    _, m = run_manifest(tmp_path, capsys, [task('t', code, cwd='sub')], env={'EVAL_K': 'v'})
    assert m['attempts'][0]['passed']


def test_duplicate_run_id_refused(tmp_path, capsys):
    home, _ = run_manifest(tmp_path, capsys, [task()])
    code, _, err = cli(capsys, 'run', tmp_path / 'suite.json', '--home', home, '--run-id', 'r1')
    assert code == 3 and 'already exists' in err


@pytest.mark.parametrize('rid', ['../x', 'a/b', 'a:b', '..', '.hidden', 'a\\b', 'x..y', '/abs'])
def test_run_id_cannot_escape_eval_dir(tmp_path, capsys, rid):
    home = tmp_path / 'h'
    code, _, err = cli(capsys, 'run', write(tmp_path, suite([task()])), '--home', home, '--run-id', rid)
    assert code == 3 and 'run id' in err
    assert [f.name for f in tmp_path.rglob('*') if f.is_file()] == ['suite.json']  # nothing written anywhere, not even outcomes
    assert cli(capsys, 'compare', rid, 'r1', '--home', home)[0] == 3


def test_reused_run_id_refused_before_any_attempt(tmp_path, capsys):
    home = tmp_path / 'h'
    outcomes.record_outcome(home, 'r1.t.1', True, kind='eval')  # e.g. a run that crashed before its manifest
    marker = tmp_path / 'ran'
    s = write(tmp_path, suite([task(code=f'open({str(marker)!r}, "w")')]))
    code, _, err = cli(capsys, 'run', s, '--home', home, '--run-id', 'r1')
    assert code == 3 and 'already exists' in err and not marker.exists()


def test_corrupt_store_refused_and_dotted_run_ids_do_not_collide(tmp_path, capsys):
    home, marker = tmp_path / 'h', tmp_path / 'ran'
    s = write(tmp_path, suite([task(code=f'open({str(marker)!r}, "w")')]))
    outcomes.store_path(home).parent.mkdir(parents=True)
    outcomes.store_path(home).write_text('{"id": 1}\n', encoding='utf-8')  # parses, breaks the schema
    code, _, _ = cli(capsys, 'run', s, '--home', home, '--run-id', 'r1')
    assert code == 3 and not marker.exists()  # refused before any attempt ran
    home2 = tmp_path / 'h2'
    assert cli(capsys, 'run', s, '--home', home2, '--run-id', 'r1.x')[0] == 0
    assert cli(capsys, 'run', s, '--home', home2, '--run-id', 'r1')[0] == 0  # r1.x's attempts are not r1's
    assert cli(capsys, 'run', s, '--home', home2, '--run-id', 'x.json')[0] == 3


def test_yolo_mode_is_not_inherited_by_suite_commands(tmp_path, capsys, monkeypatch):
    """Catalog rule 12: an agent's approval covers the `eval run` line, not the suite's commands, so YOLO stays behind."""
    monkeypatch.setenv('HERMES_YOLO_MODE', '1')
    monkeypatch.setenv('EVAL_KEEP', 'k')
    code = 'import os, sys; sys.exit(0 if "HERMES_YOLO_MODE" not in os.environ and os.environ.get("EVAL_KEEP") == "k" else 1)'
    _, m = run_manifest(tmp_path, capsys, [task('t', code)])
    assert m['attempts'][0]['passed']


def test_suite_or_arm_cannot_set_yolo_mode(tmp_path):
    for name in ('HERMES_YOLO_MODE', 'hermes_yolo_mode'):
        with pytest.raises(ev.SuiteError):
            ev.validate(suite([task()], env={name: '1'}))
    with pytest.raises(ev.SuiteError):
        ev.run_suite(tmp_path, write(tmp_path, suite([task()])), run_id='r1', extra_env={'HERMES_YOLO_MODE': '1'})


def test_nul_cwd_and_env_case_rejected():
    for bad in (suite([task(cwd='/abs')]), suite([task(cwd='../up')]), suite([task(cwd='a\\..\\b')]), suite([task(cwd='C:x')]),
                suite([{'id': 't', 'cmd': ['a\0b']}]), suite([task()], env={'K': 'a\0b'}), suite([task()], env={'Path': 'a', 'PATH': 'b'})):
        with pytest.raises(ev.SuiteError):
            ev.validate(bad)
    ev.validate(suite([task(cwd='sub/dir')]))


def test_timeout_during_check(tmp_path, capsys):
    t = task('c', check=[PY, '-c', 'import time; time.sleep(30)'], timeout_s=1)
    _, m = run_manifest(tmp_path, capsys, [t])
    a = m['attempts'][0]
    assert (a['passed'], a['reason'], a['exit_code'], a['check_exit_code']) == (False, 'timeout', 0, None)


# ---- cost window -------------------------------------------------------------------------------------------------------

def attempt(start, end, task_='t'):
    return dict(task=task_, started_at=start, ended_at=end)


def cost(home, a, llm=True):
    rows = sources.load_requests(home)
    return ev.window_cost(a, rows, [], {}, {}, llm)


def test_window_cost_known_unknown_empty_and_declared_zero(tmp_path):
    home = tmp_path / 'h'
    ledger_row(home, 1, 100.0)
    ledger_row(home, 2, 101.0)
    ledger_row(home, 3, 200.0, usage=False)
    ledger_row(home, 4, 300.0)
    known = cost(home, attempt(99, 110))
    assert known['status'] == 'known' and known['calls'] == 2
    assert known['weighted'] == 2 * 1000 * DEFAULT_WEIGHTS['output'] and known['output_tokens'] == 2000
    missing = cost(home, attempt(190, 210))
    assert missing['status'] == 'unknown' and missing['weighted'] is None and missing['unknown_calls'] == 1
    empty = cost(home, attempt(500, 510))
    assert empty['status'] == 'unknown' and empty['weighted'] is None and empty['calls'] == 0
    zero = cost(home, attempt(500, 510), llm=False)
    assert zero['status'] == 'known' and zero['weighted'] == 0.0


def test_unpriced_row_makes_cost_unknown_not_an_error(tmp_path, monkeypatch):
    home = tmp_path / 'h'
    ledger_row(home, 1, 100.0)
    monkeypatch.setattr(ev.attrib, 'weighted_or_none', lambda *a: None)
    c = cost(home, attempt(99, 110))
    assert c['status'] == 'unknown' and c['weighted'] is None and c['reason'] == 'weight unknown'


def test_run_attaches_unknown_cost_without_ledger(tmp_path, capsys):
    _, m = run_manifest(tmp_path, capsys, [task('t'), task('nollm', llm=False)])
    c = {a['task']: a['cost'] for a in m['attempts']}
    assert c['t']['status'] == 'unknown' and c['t']['weighted'] is None
    assert c['nollm']['status'] == 'known' and c['nollm']['weighted'] == 0.0


# ---- compare -----------------------------------------------------------------------------------------------------------

def manifest(tmp_path, name, passes, cost_=1.0, n=20, wall=1.0, sha='h', known=True):
    attempts = []
    for i in range(n):
        c = dict(status='known', weighted=cost_ + (i % 3) * 0.01, ttfc_s=[]) if known else dict(status='unknown', weighted=None, ttfc_s=[])
        attempts.append(dict(task='a' if i % 2 else 'b', attempt=i, passed=i < passes, reason='x', started_at=1000.0 + i,
                             ended_at=1000.0 + i + wall + (i % 3) * 0.01, cost=c))
    m = dict(version=1, run_id=name, suite='s1', suite_sha256=sha, label=name, env={}, started_at=1000.0, ended_at=2000.0,
             started='x', ended='y', attempts=attempts)
    p = tmp_path / f'{name}.json'
    p.write_text(json.dumps(m), encoding='utf-8')
    return p


def compare(capsys, base, head, *extra):
    code, out, err = cli(capsys, 'compare', base, head, '--json', *extra)
    return code, (json.loads(out) if out.strip() else None), err


def test_clear_regression_exit_1(tmp_path, capsys):
    code, r, _ = compare(capsys, manifest(tmp_path, 'b', 19), manifest(tmp_path, 'h', 8, cost_=2.0))
    assert code == 1
    assert r['metrics']['pass_rate']['verdict'] == 'regression'
    assert r['metrics']['cost_per_attempt']['verdict'] == 'regression'
    assert 'not proof' in r['note']


def test_clear_improvement_exit_0(tmp_path, capsys):
    code, r, _ = compare(capsys, manifest(tmp_path, 'b', 8, cost_=2.0), manifest(tmp_path, 'h', 19))
    assert code == 0
    assert r['metrics']['pass_rate']['verdict'] == 'improvement'
    assert r['metrics']['cost_per_attempt']['verdict'] == 'improvement'


def test_no_change_and_ttfc_not_measured(tmp_path, capsys):
    code, r, _ = compare(capsys, manifest(tmp_path, 'b', 15), manifest(tmp_path, 'h', 15), '--strict')
    assert code == 0
    assert {m['verdict'] for k, m in r['metrics'].items() if k != 'ttfc_s'} == {'no detectable change'}
    assert r['metrics']['ttfc_s']['verdict'] == 'not measured'


def test_small_n_is_inconclusive_and_strict_exits_4(tmp_path, capsys):
    b, h = manifest(tmp_path, 'b', 3, n=4), manifest(tmp_path, 'h', 1, n=4)
    code, r, _ = compare(capsys, b, h)
    assert code == 0 and r['metrics']['pass_rate']['verdict'] == 'inconclusive'
    assert compare(capsys, b, h, '--strict')[0] == 4


def test_unknown_cost_is_excluded_and_counted(tmp_path, capsys):
    code, r, _ = compare(capsys, manifest(tmp_path, 'b', 15), manifest(tmp_path, 'h', 15, known=False))
    c = r['metrics']['cost_per_attempt']
    assert c['verdict'] == 'inconclusive' and c['unknown_excluded'] == [0, 20] and c['head_n'] == 0 and code == 0


def test_suite_hash_mismatch_refused_unless_allowed(tmp_path, capsys):
    b, h = manifest(tmp_path, 'b', 15), manifest(tmp_path, 'h', 15, sha='other')
    code, out, err = cli(capsys, 'compare', b, h)
    assert code == 3 and 'different suites' in err and not out
    assert compare(capsys, b, h, '--allow-suite-change')[0] == 0


def test_compare_by_run_id_and_missing_manifest(tmp_path, capsys):
    home = tmp_path / 'h'
    d = home / 'tokenscope' / 'eval'
    d.mkdir(parents=True)
    for n in ('b', 'h'):
        (d / f'{n}.json').write_text(manifest(tmp_path, n, 15).read_text(encoding='utf-8'), encoding='utf-8')
    assert cli(capsys, 'compare', 'b', 'h', '--home', home)[0] == 0
    assert cli(capsys, 'compare', 'b', 'nope', '--home', home)[0] == 3


def test_verdict_material_but_interval_spans_zero_is_inconclusive():
    assert ev._verdict(-0.1, 0.5, 0.3, 0.1, 20, True) == 'inconclusive'
    assert ev._verdict(-0.1, 0.5, 0.05, 0.1, 20, True) == 'no detectable change'


def test_mean_diff_base_zero_and_small_unknown_share():
    assert ev._mean_diff([0.0] * 10, [0.0] * 10)['verdict'] == 'no detectable change'
    assert ev._mean_diff([0.0] * 10, [1.0] * 10)['verdict'] == 'inconclusive'
    r = ev._mean_diff([1.0] * 20, [1.0] * 20, unknown=(2, 3))  # 9% and 13% unknown: still conclusive
    assert r['verdict'] == 'no detectable change' and r['unknown_excluded'] == [2, 3]
    assert ev._mean_diff([1.0] * 20, [1.0] * 20, unknown=(6, 0))['verdict'] == 'inconclusive'


def corrupt(tmp_path, name, mutate):
    p = manifest(tmp_path, name, 15)
    m = json.loads(p.read_text(encoding='utf-8'))
    mutate(m)
    p.write_text(json.dumps(m), encoding='utf-8')
    return p


@pytest.mark.parametrize('mutate', [
    lambda m: m['attempts'][0].update(passed='yes'),
    lambda m: m['attempts'][0].update(started_at='soon'),
    lambda m: m['attempts'][0].update(ended_at=float('nan')),
    lambda m: m['attempts'][0]['cost'].update(status='maybe'),
    lambda m: m['attempts'][0]['cost'].update(weighted='1'),
    lambda m: m['attempts'][0]['cost'].update(ttfc_s=[1, 'x']),
    lambda m: m['attempts'][0].update(task=5),
    lambda m: m.update(started_at='x'), lambda m: m.update(run_id=None), lambda m: m.update(label=1), lambda m: m.update(attempts=[1]),
])
def test_malformed_manifest_exits_3(tmp_path, capsys, mutate):
    good, bad = manifest(tmp_path, 'g', 15), corrupt(tmp_path, 'bad', mutate)
    code, out, err = cli(capsys, 'compare', good, bad)
    assert code == 3 and not out and 'not a readable eval manifest' in err


def test_list_skips_corrupt_manifest(tmp_path, capsys):
    home, _ = run_manifest(tmp_path, capsys, [task()])
    d = home / 'tokenscope' / 'eval'
    (d / 'bad.json').write_text(json.dumps({'version': 1, 'attempts': [{'task': 't'}]}), encoding='utf-8')
    (d / 'junk.json').write_text('{', encoding='utf-8')
    code, out, _ = cli(capsys, 'list', '--home', home, '--json')
    assert code == 0 and [r['run_id'] for r in json.loads(out)] == ['r1']


def test_run_id_wins_over_same_named_file_in_cwd(tmp_path, capsys, monkeypatch):
    home = tmp_path / 'h'
    d = home / 'tokenscope' / 'eval'
    d.mkdir(parents=True)
    for n in ('b', 'h'):
        (d / f'{n}.json').write_text(manifest(tmp_path, n, 15).read_text(encoding='utf-8'), encoding='utf-8')
    (tmp_path / 'b').write_text('not json', encoding='utf-8')  # a file named like the run id
    monkeypatch.chdir(tmp_path)
    assert cli(capsys, 'compare', 'b', 'h', '--home', home)[0] == 0


# ---- list --------------------------------------------------------------------------------------------------------------

def test_list_runs(tmp_path, capsys):
    home, _ = run_manifest(tmp_path, capsys, [task('ok'), task('bad', 'raise SystemExit(1)')])
    code, out, _ = cli(capsys, 'list', '--home', home, '--json')
    assert code == 0
    (row,) = json.loads(out)
    assert (row['run_id'], row['suite'], row['label'], row['attempts'], row['passed']) == ('r1', 's1', 'base', 2, 1)
    code, out, _ = cli(capsys, 'list', '--home', home)
    assert 'r1' in out and '1/2' in out
    assert 'no eval runs' in cli(capsys, 'list', '--home', tmp_path / 'empty')[1]
