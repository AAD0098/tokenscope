import json
import re
import sqlite3

import pytest

from tokenscope import outcomes
from tokenscope.cli import main
from tokenscope.core import record

NOW = 1_800_000_000.0


def call(db, n, sid, start, out=1000):
    usage = {'input_tokens': 0, 'cache_read_tokens': 0, 'cache_write_tokens': 0, 'output_tokens': out, 'prompt_tokens': 0}
    assert record(db, 'post_api_request', {'api_request_id': f'r{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': start + 1, 'usage': usage, 'provider': 'p'})


@pytest.fixture
def home(tmp_path):
    h = tmp_path / 'hermes'
    (h / 'profiles' / 'coder').mkdir(parents=True)
    root = h / 'tokenscope' / 'ledger.sqlite3'
    kid = h / 'profiles' / 'coder' / 'tokenscope' / 'ledger.sqlite3'
    call(root, 1, 'a', NOW + 10)
    call(root, 2, 'a', NOW + 20)
    call(kid, 3, 'a-kid', NOW + 30)  # delegated child of a, other profile
    call(root, 4, 'b', NOW + 110)
    call(root, 5, 'c', NOW + 210)
    call(root, 6, 'd', NOW + 310)
    with sqlite3.connect(h / 'state.db') as c:
        c.execute('CREATE TABLE sessions (id, model, cwd, git_repo_root, parent_session_id)')
        c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', [(i, None, None, None, p) for i, p in (
            ('a', None), ('a-kid', 'a'), ('b', None), ('c', None), ('d', None))])
    return h


def unit():
    from tokenscope.diagnose import DEFAULT_WEIGHTS
    return 1000 * DEFAULT_WEIGHTS['output']


def run(capsys, *args):
    code = main(['outcomes', '--json', *map(str, args)])
    cap = capsys.readouterr()
    return code, (json.loads(cap.out) if cap.out.strip() else None), cap.err


def test_jsonl_session_tree_join_and_unjoined(home, tmp_path, capsys):
    f = tmp_path / 'r.jsonl'
    f.write_text('\n'.join(json.dumps(o) for o in [
        {'id': 't1', 'passed': True, 'session_id': 'a'},  # a (2 calls) + delegated child (1 call)
        {'id': 't2', 'passed': False, 'session_id': 'b'},
        {'id': 't3', 'passed': True, 'session_id': 'nope'},
        {'id': 't4', 'passed': True},
        {'id': 't5', 'passed': True, 'started_at': NOW + 200, 'ended_at': NOW + 250},  # window join: only c
        {'id': 't6', 'passed': False, 'started_at': '2000-01-01T00:00:00Z', 'ended_at': '2000-01-01T00:01:00Z'}]) + '\n\n')
    code, d, _ = run(capsys, '--results', f, '--home', home)
    u = unit()
    assert code == 0 and (d['tasks'], d['passed'], d['failed'], d['unjoined']) == (6, 4, 2, 3)
    assert d['total_weighted'] == 5 * u  # a-tree 3, b 1, c 1
    assert d['mean_weighted_per_task'] == round(5 * u / 3, 2) and d['joined_successes'] == 2
    assert d['weighted_per_success'] == 2.5 * u
    assert {x['id'] for x in d['unjoined_tasks']} == {'t3', 't4', 't6'}
    assert d['label'] == 'proxy, not billing'


def test_profile_flag_limits_window_join(home, tmp_path, capsys):
    f = tmp_path / 'r.jsonl'
    f.write_text(json.dumps({'id': 'w', 'passed': True, 'started_at': NOW, 'ended_at': NOW + 60}))
    assert run(capsys, '--results', f, '--home', home)[1]['total_weighted'] == 3 * unit()
    assert run(capsys, '--results', f, '--home', home, '--profile', 'coder')[1]['total_weighted'] == unit()


def test_zero_successes_is_undefined_not_zero(home, tmp_path, capsys):
    f = tmp_path / 'r.jsonl'
    f.write_text(json.dumps({'id': 't', 'passed': False, 'session_id': 'b'}))
    code, d, _ = run(capsys, '--results', f, '--home', home)
    assert code == 0 and d['weighted_per_success'] is None and d['weighted_per_success_ci95'] is None
    assert d['weighted_per_success_text'] == 'undefined: 0 joined successes' and d['pass_rate'] == 0.0
    main(['outcomes', '--results', str(f), '--home', str(home)])
    assert 'undefined: 0 joined successes' in capsys.readouterr().out


def test_junit_parsing(home, tmp_path, capsys):
    f = tmp_path / 'r.xml'
    f.write_text('''<?xml version="1.0"?><testsuites><testsuite name="s">
      <testcase name="ok"><properties><property name="hermes_session_id" value="a"/></properties></testcase>
      <testcase name="bad"><failure message="x"/><properties><property name="hermes_session_id" value="b"/></properties></testcase>
      <testcase name="err"><error/></testcase>
      <testcase name="skip"><skipped/></testcase>
      <testcase name="win" timestamp="1970-01-01T00:00:00+00:00" time="1"/>
    </testsuite></testsuites>''')
    tasks = outcomes.parse_file(f)
    assert [(t['id'], t['passed'], t['session_id']) for t in tasks] == [('ok', True, 'a'), ('bad', False, 'b'),
                                                                        ('err', False, None), ('win', True, None)]
    assert tasks[3]['start'] == 0 and tasks[3]['end'] == 1 and tasks[2]['start'] is None
    code, d, _ = run(capsys, '--results', f, '--home', home)
    assert (d['tasks'], d['passed'], d['unjoined']) == (4, 2, 2)


@pytest.mark.parametrize('body', ['<!DOCTYPE x [<!ENTITY a "b">]><testsuite><testcase name="t">&a;</testcase></testsuite>',
                                  '<!doctype x><testsuite/>', '<testsuite><!ENTITY y "z"></testsuite>'])
def test_junit_rejects_doctype_and_entities(tmp_path, capsys, body):
    f = tmp_path / 'r.xml'
    f.write_text(body)
    code, d, err = run(capsys, '--results', f, '--home', tmp_path)
    assert code == 3 and d is None and 'DOCTYPE' in err


def test_promptfoo_parsing(home, tmp_path, capsys):
    f = tmp_path / 'p.json'
    f.write_text(json.dumps({'results': {'results': [
        {'id': 'p1', 'success': True, 'metadata': {'hermes_session_id': 'a'}},
        {'description': 'p2', 'success': False, 'testCase': {'vars': {'hermes_session_id': 'b'}}},
        {'success': True, 'testIdx': 7}]}}))
    tasks = outcomes.parse_file(f)
    assert [(t['id'], t['passed'], t['session_id']) for t in tasks] == [('p1', True, 'a'), ('p2', False, 'b'), ('test-7', True, None)]
    code, d, _ = run(capsys, '--results', f, '--home', home, '--format', 'promptfoo')
    assert d['unjoined'] == 1 and d['total_weighted'] == 4 * unit()


@pytest.mark.parametrize('text', ['{"id": "x"}', 'not json', '{"id": "x", "passed": 1}',
                                  '{"id": "x", "passed": true, "started_at": 1}', '',
                                  '{"id": "x", "passed": true}\n{"id": "x", "passed": false}'])
def test_bad_inputs_exit_3(tmp_path, capsys, text):
    f = tmp_path / 'r.jsonl'
    f.write_text(text)
    assert run(capsys, '--results', f, '--home', tmp_path)[0] == 3
    assert run(capsys, '--results', tmp_path / 'missing', '--home', tmp_path)[0] == 3


def test_wilson_known_values():
    lo, hi = outcomes.wilson(8, 10)
    assert round(lo, 4) == 0.4902 and round(hi, 4) == 0.9433
    lo, hi = outcomes.wilson(0, 10)
    assert lo == 0 and round(hi, 4) == 0.2775
    assert outcomes.wilson(10, 10)[1] == pytest.approx(1.0) and outcomes.wilson(0, 0) is None


def synthetic(costs, passes):
    return [dict(id=f't{i}', passed=p, cost=c, unjoined=None) for i, (c, p) in enumerate(zip(costs, passes))]


def test_bootstrap_is_deterministic_and_brackets_point():
    t = synthetic([10, 20, 30, 40, 50, 60], [True, True, False, True, True, False])
    a, b = outcomes.report(t, seed=3, resamples=500), outcomes.report(t, seed=3, resamples=500)
    assert a == b and a['weighted_per_success'] == 52.5
    lo, hi = a['weighted_per_success_ci95']
    assert lo <= 52.5 <= hi and lo < hi
    assert outcomes.report(t, seed=4, resamples=500)['weighted_per_success_ci95'] != a['weighted_per_success_ci95']
    assert outcomes.report(synthetic([5], [True]))['weighted_per_success_ci95'] is None  # one task: no interval


def test_paired_baseline():
    base = synthetic([100, 100, 100, 100], [True, True, True, False])
    cur = synthetic([50, 50, 50, 50, 70], [True, True, True, False, True])  # t4 only in current
    p = outcomes.paired(base, cur, seed=0, resamples=300)
    assert p['paired_tasks'] == 4 and p['baseline_weighted_per_success'] == 133.33 and p['current_weighted_per_success'] == 66.67
    assert p['difference'] == -66.67 and p['ci95'][0] <= p['ci95'][1] and 'not proof' in p['note']
    none = outcomes.paired(synthetic([1, 1], [False, False]), synthetic([1, 1], [True, True]))
    assert none['difference'] is None and 'undefined: 0 joined successes' in none['difference_text']
    assert outcomes.paired(synthetic([1], [True]), [])['difference_text'] == 'no paired tasks'


def test_paired_baseline_withholds_the_interval_when_tasks_share_calls():
    base = synthetic([100, 100, 100], [True, True, True])
    cur = synthetic([50, 50, 50], [True, True, True])
    for i, t in enumerate(cur):
        t['rowweights'] = {('p', 'shared'): 50} if i < 2 else {('p', f'own{i}'): 50}
    p = outcomes.paired(base, cur, seed=0, resamples=100)
    assert p['difference'] is not None and p['overlapping_tasks'] == 2 and p['ci95'] is None
    assert 'tasks share calls' in outcomes.render(outcomes.report(cur), p)


def test_cli_baseline_end_to_end(home, tmp_path, capsys):
    a, b = tmp_path / 'cur.jsonl', tmp_path / 'base.jsonl'
    a.write_text('\n'.join(json.dumps({'id': i, 'passed': True, 'session_id': s}) for i, s in (('x', 'b'), ('y', 'c'))))
    b.write_text('\n'.join(json.dumps({'id': i, 'passed': True, 'session_id': s}) for i, s in (('x', 'a'), ('y', 'd'))))
    code, d, _ = run(capsys, '--results', a, '--baseline', b, '--home', home, '--resamples', '100')
    assert code == 0 and d['baseline']['paired_tasks'] == 2
    assert d['baseline']['difference'] == -unit()


def nousage(db, n, sid, start):
    assert record(db, 'post_api_request', {'api_request_id': f'r{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': start + 1, 'provider': 'p'})


def test_profile_flag_keeps_cross_profile_session_join(home, tmp_path, capsys):
    f = tmp_path / 'r.jsonl'
    f.write_text(json.dumps({'id': 't', 'passed': True, 'session_id': 'a'}))  # a (root profile) + a-kid (coder)
    assert run(capsys, '--results', f, '--home', home, '--profile', 'coder')[1]['total_weighted'] == 3 * unit()


def test_unknown_usage_is_unjoined_or_partial_never_zero(home, tmp_path, capsys):
    root = home / 'tokenscope' / 'ledger.sqlite3'
    nousage(root, 20, 'u', NOW + 400)  # session u: no usage at all
    nousage(root, 21, 'b', NOW + 120)  # session b: one known call (r4) + one unknown
    f = tmp_path / 'r.jsonl'
    f.write_text('\n'.join(json.dumps(o) for o in [
        {'id': 'tu', 'passed': True, 'session_id': 'u'}, {'id': 'tb', 'passed': True, 'session_id': 'b'},
        {'id': 'tw', 'passed': True, 'started_at': NOW + 395, 'ended_at': NOW + 405}]))
    d = run(capsys, '--results', f, '--home', home)[1]
    assert {x['id']: x['reason'] for x in d['unjoined_tasks']} == {'tu': 'usage not reported', 'tw': 'usage not reported'}
    assert d['joined'] == 1 and d['partially_unknown'] == 1 and d['total_weighted'] == unit()
    main(['outcomes', '--results', str(f), '--home', str(home)])
    assert '1 joined tasks include calls with unknown usage' in capsys.readouterr().out


def test_overlapping_tasks_count_each_call_once(home, tmp_path, capsys):
    f = tmp_path / 'r.jsonl'
    f.write_text('\n'.join(json.dumps(o) for o in [
        {'id': 't1', 'passed': True, 'session_id': 'a'}, {'id': 't2', 'passed': True, 'session_id': 'a'},
        {'id': 't3', 'passed': True, 'session_id': 'a-kid'}, {'id': 't4', 'passed': True, 'session_id': 'b'}]))
    d = run(capsys, '--results', f, '--home', home)[1]
    assert d['overlapping_tasks'] == 3 and d['total_weighted'] == 4 * unit()  # a-tree 3 calls once, b 1
    assert d['weighted_per_success'] == unit()
    assert d['weighted_per_success_ci95'] is None  # per-task costs double count shared calls: no interval
    main(['outcomes', '--results', str(f), '--home', str(home)])
    assert 'no interval: tasks share calls' in capsys.readouterr().out


def test_junit_same_test_name_in_two_classes(tmp_path):
    f = tmp_path / 'r.xml'
    f.write_text('<testsuite><testcase classname="A" name="t"/><testcase classname="B" name="t"><failure/></testcase>'
                 '<testcase name="t"/></testsuite>')
    assert [t['id'] for t in outcomes.parse_file(f)] == ['A.t', 'B.t', 't']


def test_junit_rejects_other_encodings_and_expat_guard(tmp_path, monkeypatch):
    f = tmp_path / 'r.xml'
    f.write_text('<?xml version="1.0" encoding="cp037"?><testsuite/>')
    with pytest.raises(outcomes.InputError, match='encoding'):
        outcomes.parse_file(f)
    f.write_text('<?xml version="1.0" encoding="UTF-8"?><testsuite><testcase name="ok"/></testsuite>')
    assert len(outcomes.parse_file(f)) == 1
    monkeypatch.setattr(outcomes, '_DTD', re.compile('(?!x)x'))  # the regex sees nothing: expat must still refuse
    for body in ('<!DOCTYPE x><testsuite/>', '<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>'):
        f.write_text(body)
        with pytest.raises(outcomes.InputError, match='DOCTYPE'):
            outcomes.parse_file(f)


def _os_error_clock(monkeypatch):
    """Windows raises OSError [Errno 22] for times before 1970 or past year 9999; force it on every OS."""
    def timestamp():
        raise OSError(22, 'Invalid argument')

    class Dt:
        @staticmethod
        def fromisoformat(s):
            return type('Parsed', (), {'timestamp': staticmethod(timestamp)})()
    monkeypatch.setattr(outcomes, 'datetime', type('M', (), {'datetime': Dt}))


def test_ts_os_error_from_the_platform_clock_is_a_bad_time(monkeypatch):
    _os_error_clock(monkeypatch)
    with pytest.raises(ValueError, match='bad time'):
        outcomes._ts('1960-01-01T00:00:00')


def test_pre_epoch_recorded_time_is_an_input_error_not_a_crash(tmp_path, monkeypatch):
    _os_error_clock(monkeypatch)
    p = outcomes.store_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text('{"id":"a","passed":true,"started_at":"1960-01-01T00:00:00","ended_at":"1960-01-02T00:00:00"}\n', encoding='utf-8')
    with pytest.raises(outcomes.InputError, match='line 1'):
        outcomes.load_store(tmp_path)
    with pytest.raises(ValueError, match='bad --start/--end'):
        outcomes.record_outcome(tmp_path, 'b', True, start='1960-01-01', end='1960-01-02')
