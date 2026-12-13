import json
import subprocess
import sys
import time

import pytest

from tokenscope.cli import main
from tokenscope import outcomes, routing
from test_v2 import call

MULT = '{"big": 2, "small": 0.5}'
BASE = ['--multipliers', MULT]


def build(tmp_path, n_small_pass=40, n_small=40, days_ago=3600):
    """Ledger of big-model main traffic plus small-model tasks with recorded outcomes."""
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    t, n = time.time() - days_ago, 0
    for j in range(12):
        call(db, n, f'b{j}', t, t + 1, 1000, out=100, model='big')
        n += 1
        t += 10
    for j in range(n_small):
        call(db, n, f'sm{j}', t, t + 1, 500, out=50, model='small')
        n += 1
        t += 10
    store = home / 'tokenscope'
    store.mkdir(parents=True, exist_ok=True)
    with open(store / 'outcomes.jsonl', 'w', encoding='utf-8') as f:
        for j in range(n_small):
            f.write(json.dumps(dict(id=f'sm{j}', passed=j < n_small_pass, session_id=f'sm{j}', kind='test')) + '\n')
    return home


def rows_synth(n_main=20, n_aux=20):
    out = []
    for i in range(n_main):
        out.append(dict(profile='p', event_id=f'm{i}', kind='main', session_id=f's{i % 4}', started_at=1e6 + i, model='big',
                        input_tokens=1000, cached_input_tokens=0, cache_write_tokens=0, output_tokens=100, aux_task=None))
    for i in range(n_aux):
        out.append(dict(profile='p', event_id=f'a{i}', kind='auxiliary', session_id=f's{i % 4}', started_at=1e6 + 100 + i, model='big',
                        input_tokens=3000, cached_input_tokens=0, cache_write_tokens=0, output_tokens=10, aux_task='title'))
    return out


class A:  # minimal args namespace
    def __init__(self, **kw):
        self.__dict__.update(dict(quality_target=0.7, to=None, days=14, holdout_days=None, max_candidates=200, top=10,
                                  token_ratio='0.75,1.25', no_switch_penalty=False, profile=None), **kw)


def tasks_for(passed, total):
    return [outcomes._task(f't{i}', i < passed, f't{i}') for i in range(total)]


def run_rec(rows, tasks, args=None, mult=None, now=1e6 + 1000, small_at=1e6, small='small'):
    """`small_at`: when the (recorded) calls of the tasks' sessions ran; they are the only rows the outcome join can see."""
    from tokenscope import route_recommend as rr
    mult = mult or {'big': 2.0, 'small': 0.5}
    srows = [dict(profile='p', event_id=f'o{i}', kind='main', session_id=f't{i}', started_at=small_at + i, model=small, input_tokens=500,
                  cached_input_tokens=0, cache_write_tokens=0, output_tokens=50, aux_task=None) for i in range(len(tasks))]
    return rr.recommend(rows + srows, {}, mult, tasks, args or A(days=1), now)


def test_no_admissible_target_gives_no_recommendation_with_reason():
    d = run_rec(rows_synth(), tasks_for(1, 3))
    assert not d['recommended'] and d['policy'] is None and d['admissible_targets'] == []
    assert any('small: 3 recorded tasks, lower bound' in r for r in d['reasons'])
    assert d['inadmissible_targets'][0]['tasks'] == 3


def test_admissible_target_recommends_aux_to_target():
    d = run_rec(rows_synth(n_main=0), tasks_for(40, 40))
    assert d['recommended'] and d['sample'] == 'IN-SAMPLE'
    (rule,) = d['policy']['rules']
    assert rule['when'] == dict(kind='auxiliary') and rule['route_to'] == 'small'
    assert d['in_sample']['change_pct'][2] < 0
    routing.parse_policy(d['policy'])  # accepted by the simulator's own schema


def test_greedy_adds_second_rule_only_when_it_helps():
    rows = rows_synth()
    for r in rows:
        r['profile'] = 'p' if r['kind'] == 'auxiliary' else 'q'  # no single rule covers both kinds of traffic
    d = run_rec(rows, tasks_for(40, 40))
    assert len(d['policy']['rules']) == 2 and d['recommended']
    one = d['candidates'][0]['simulated_units'][1]
    assert d['in_sample']['simulated_units'][1] < one
    only_aux = run_rec(rows_synth(n_main=0), tasks_for(40, 40))
    assert len(only_aux['policy']['rules']) == 1


def test_robustness_failure_is_not_recommended():
    d = run_rec(rows_synth(n_main=0), tasks_for(40, 40), A(days=1, token_ratio='0.75,1.6'), mult={'big': 1.0, 'small': 0.7})
    assert d['in_sample']['change_pct'][1] < 0 < d['in_sample']['change_pct'][2]  # point saves, high end does not
    assert d['policy'] is not None and not d['recommended'] and any('no robust saving' in r for r in d['reasons'])
    from tokenscope import route_recommend as rr
    assert 'NOT RECOMMENDED' in rr.render(d)


def test_holdout_labels_and_empty_side_refusal():
    from tokenscope.counterfactual import InputError
    rows = rows_synth()
    for i, r in enumerate(rows):
        r['started_at'] = 1e6 + (i % 20) * 40  # spread across the window
    d = run_rec(rows, tasks_for(40, 40), A(days=1, holdout_days=0.4 / 86400 * 400), now=1e6 + 800)
    assert d['sample'].startswith('OUT-OF-SAMPLE') and d['out_of_sample'] and d['in_sample']
    with pytest.raises(InputError):
        run_rec(rows_synth(), tasks_for(40, 40), A(days=1, holdout_days=1), now=1e6 + 1000)  # holdout >= window
    with pytest.raises(InputError):  # holdout window with no calls
        run_rec(rows_synth(), tasks_for(40, 40), A(days=1, holdout_days=1 / 86400 * 10), now=1e6 + 900)


def test_hindsight_keys_never_appear_in_candidates():
    from tokenscope import route_recommend as rr
    cs, total = rr.candidates(rows_synth(), ['small'], 200)
    keys = {k for c in cs for k in c['when']}
    assert keys <= {'kind', 'aux_task', 'profile', 'input_tokens_lt', 'call_index_lt'}
    assert not any(routing.HINDSIGHT.search(k) for k in keys)
    assert len(rr.candidates(rows_synth(), ['small'], 3)[0]) == 3 and total == len(cs)
    assert (cs, total) == rr.candidates(rows_synth(), ['small'], 200)


def test_deterministic():
    a = json.dumps(run_rec(rows_synth(), tasks_for(40, 40)), sort_keys=True)
    assert a == json.dumps(run_rec(rows_synth(), tasks_for(40, 40)), sort_keys=True)


def test_cli_required_target_json_write_and_simulate(tmp_path, capsys):
    home = build(tmp_path)
    with pytest.raises(SystemExit) as e:
        main(['route', 'recommend', '--home', str(home), *BASE])
    assert e.value.code == 2
    capsys.readouterr()
    out = tmp_path / 'policy.json'
    args = ['route', 'recommend', '--home', str(home), '--quality-target', '0.7', *BASE, '--write', str(out), '--json']
    assert main(args) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['schema'] == 'tokenscope.route.recommend.v1'
    assert {'label', 'policy', 'recommended', 'candidates', 'inadmissible_targets', 'caveats', 'sample'} <= set(d)
    assert d['recommended'] and out.is_file()
    assert main(['route', 'simulate', str(out), '--home', str(home), *BASE]) == 0
    capsys.readouterr()
    assert main(args) == 3 and 'exists' in capsys.readouterr().err
    assert main([*args, '--force']) == 0


def test_write_refuses_overwrite_and_force_passes_simulate(tmp_path, capsys, monkeypatch):
    from tokenscope import route_recommend as rr
    home = build(tmp_path)
    monkeypatch.setattr(rr, 'recommend', lambda *a: dict(
        policy=dict(name='recommended', rules=[dict(id='r', when=dict(kind='main'), route_to='small')], default=None), recommended=True,
        label='', quality_target=0.7, sample='IN-SAMPLE', holdout_days=None, in_sample={}, out_of_sample=None, reasons=[], candidates=[],
        admissible_targets=[], inadmissible_targets=[], caveats=[]))
    out = tmp_path / 'p.json'
    out.write_text('old', encoding='utf-8')
    args = ['route', 'recommend', '--home', str(home), '--quality-target', '0.7', *BASE, '--write', str(out), '--json']
    assert main(args) == 3 and out.read_text(encoding='utf-8') == 'old' and 'exists' in capsys.readouterr().err
    assert main([*args, '--force']) == 0
    capsys.readouterr()
    assert main(['route', 'simulate', str(out), '--home', str(home), *BASE]) == 0
    assert not list(tmp_path.glob('.route-policy-*'))


def test_target_without_multiplier_exits_3(tmp_path, capsys):
    home = build(tmp_path)
    assert main(['route', 'recommend', '--home', str(home), '--quality-target', '0.7', '--to', 'nope', *BASE]) == 3
    assert 'no multiplier' in capsys.readouterr().err


def late_aux(n=20, cached=0):
    return [dict(profile='p', event_id=f'l{i}', kind='auxiliary', session_id=f'h{i}', started_at=1e6 + 700 + i, model='big',
                 input_tokens=3000, cached_input_tokens=cached, cache_write_tokens=0, output_tokens=10, aux_task='title') for i in range(n)]


HOLD = A(days=1, holdout_days=400 / 86400)  # now = 1e6 + 1000: the cut is 1e6 + 600


def test_holdout_outcomes_after_the_cut_cannot_make_a_target_admissible():
    rows = rows_synth(n_main=0) + late_aux()
    leak = run_rec(rows, tasks_for(40, 40), HOLD, small_at=1e6 + 800)  # 40 passing tasks, all of them after the cut
    assert leak['admissible_targets'] == [] and leak['policy'] is None
    assert any('small: 0 recorded tasks' in r for r in leak['reasons'])
    control = run_rec(rows, tasks_for(40, 40), HOLD, small_at=1e6)  # same tasks before the cut: admissible
    assert control['admissible_targets'] == ['small']
    assert control['out_of_sample']['quality']['gate'] in ('no outcome data', 'not verified')  # separate holdout-window gate
    assert run_rec(rows, tasks_for(40, 40), A(days=1), small_at=1e6 + 800)['admissible_targets'] == ['small']  # no holdout: all data


def small_row(i, t, sid=None):
    return dict(profile='p', event_id=f'x{i}_{t}', kind='main', session_id=sid or f't{i}', started_at=t, model='small', input_tokens=500,
                cached_input_tokens=0, cache_write_tokens=0, output_tokens=50, aux_task=None)


def test_sessions_spanning_the_cut_are_in_neither_gate():
    from tokenscope import route_recommend as rr
    rows = rows_synth(n_main=0) + late_aux()
    span = [small_row(i, 1e6 + 590 + k * 100) for i in range(40) for k in range(3)]  # one call at cut-10s, the rest after
    d = rr.recommend(rows + span, {}, {'big': 2.0, 'small': 0.5}, tasks_for(40, 40), HOLD, 1e6 + 1000)
    assert d['admissible_targets'] == [] and any('small: 0 recorded tasks' in r for r in d['reasons'])
    post = [small_row(i, 1e6 + 800 + k) for i in range(40) for k in range(2)]  # wholly after: holdout gate sees them
    d = rr.recommend(rows + [small_row(0, 1e6)] + post, {}, {'big': 2.0, 'small': 0.5}, tasks_for(40, 40), HOLD, 1e6 + 1000)
    assert d['admissible_targets'] == [] and d['policy'] is None
    train = [small_row(i, 1e6 + k) for i in range(40) for k in range(2)]
    hold = [small_row(100 + i, 1e6 + 800 + i) for i in range(40)]
    ts = tasks_for(40, 40) + [outcomes._task(f't{100 + i}', False, f't{100 + i}') for i in range(40)]
    d = rr.recommend(rows + train + hold, {}, {'big': 2.0, 'small': 0.5}, ts, HOLD, 1e6 + 1000)
    q = d['out_of_sample']['quality']
    assert d['admissible_targets'] == ['small'] and q['required'] is False and q['by_model']['small']['tasks'] == 40
    assert not d['recommended'] and any('contradict the quality target' in r for r in d['reasons'])


def test_relevant_keeps_pre_window_calls_of_straddling_sessions():
    from tokenscope import route_recommend as rr
    rows = [small_row(0, 10, 'a'), small_row(1, 20, 'a'), small_row(2, 5, 'b'), small_row(3, 30, 'c')]
    assert sorted(r['event_id'] for r in rr._relevant(rows, 15)) == ['x0_10', 'x1_20', 'x3_30']


def test_write_falls_back_to_exclusive_create_without_links(tmp_path, monkeypatch):
    import os
    from tokenscope import route_recommend as rr
    from tokenscope.counterfactual import InputError
    monkeypatch.setattr(os, 'link', lambda *a: (_ for _ in ()).throw(OSError('no links')))
    policy = dict(name='recommended', rules=[dict(id='r', when=dict(kind='main'), route_to='small')], default=None)
    out = tmp_path / 'd' / 'p.json'
    out.parent.mkdir()
    rr._write(out, policy, False)
    assert json.loads(out.read_text(encoding='utf-8')) == policy and sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob('*')) == ['d', 'd/p.json']
    with pytest.raises(InputError, match='exists'):
        rr._write(out, policy, False)


def test_write_temp_is_beside_the_target_and_removed(tmp_path, monkeypatch):
    import os
    import tempfile
    from tokenscope import route_recommend as rr
    policy = dict(name='recommended', rules=[], default=None)
    out = tmp_path / 'd' / 'p.json'
    out.parent.mkdir()
    made = []
    real = tempfile.mkstemp
    monkeypatch.setattr(tempfile, 'mkstemp', lambda **k: made.append(real(**k)) or made[-1])
    rr._write(out, policy, False)
    rr._write(out, policy, True)
    assert len(made) == 2
    for _, tmp in made:
        assert os.path.dirname(tmp) == os.path.realpath(out.parent) and not os.path.lexists(tmp)


def test_failed_exclusive_create_leaves_no_partial_policy(tmp_path, monkeypatch):
    import os
    from tokenscope import route_recommend as rr
    monkeypatch.setattr(os, 'link', lambda *a: (_ for _ in ()).throw(OSError('no links')))
    real_fdopen = os.fdopen
    out = tmp_path / 'p.json'

    class Full:
        def __init__(self, fd):
            self.f = real_fdopen(fd, 'w', encoding='utf-8')
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.f.close()
        def write(self, data):
            self.f.write(data[:5])
            raise OSError(28, 'No space left on device')

    def fake(fd, *a, **k):
        return Full(fd) if os.path.exists(out) else real_fdopen(fd, *a, **k)
    monkeypatch.setattr(os, 'fdopen', fake)
    with pytest.raises(OSError):
        rr._write(out, dict(name='recommended', rules=[], default=None), False)
    assert list(tmp_path.iterdir()) == []


def test_candidate_cap_interleaves_targets_and_reports_truncation():
    from tokenscope import route_recommend as rr
    cs, total = rr.candidates(rows_synth(), ['aaa', 'small'], 4)
    assert {c['route_to'] for c in cs} == {'aaa', 'small'} and len(cs) == 4 and total > 4
    d = run_rec(rows_synth(n_main=0), tasks_for(40, 40), A(days=1, max_candidates=2))
    assert any('candidates truncated: 2 of' in r for r in d['reasons'])


def test_greedy_pool_is_capped(monkeypatch):
    from tokenscope import route_recommend as rr
    rows = rows_synth()
    for r in rows:
        r['profile'] = 'p' if r['kind'] == 'auxiliary' else 'q'
    rules_tried = []
    real = rr._eval
    monkeypatch.setattr(rr, '_eval', lambda rows_, meta, mult, rules, *a: rules_tried.append(len(rules)) or real(rows_, meta, mult, rules, *a))
    for cap in (1, 2):
        monkeypatch.setattr(rr, 'MAX_POOL', cap)
        rules_tried.clear()
        _, chosen, _, total = rr.search(rows, {}, {'big': 2.0, 'small': 0.5}, ['small'], 0, (0.75, 1.25), True, 200)
        assert rules_tried.count(1) == total  # every candidate is a single rule
        assert chosen and rules_tried.count(2) >= 1  # a composition round actually ran
        for k in range(2, len(chosen) + 2):  # round k tries pool-many compositions of k rules
            assert rules_tried.count(k) <= cap


def test_actual_zero_gives_no_candidate():
    from tokenscope import route_recommend as rr
    zero = [dict(r, input_tokens=0, output_tokens=0) for r in rows_synth(n_main=0)]
    assert rr.search(zero, {}, {'big': 2.0, 'small': 0.5}, ['small'], 0, (0.75, 1.25), True, 200)[:3] == ([], [], None)


def test_max_candidates_above_the_bound_and_bad_multipliers_exit_3(tmp_path, capsys):
    home = build(tmp_path)
    base = ['route', 'recommend', '--home', str(home), '--quality-target', '0.7']
    assert main([*base, *BASE, '--max-candidates', '1001']) == 3 and '<= 1000' in capsys.readouterr().err
    (home / 'tokenscope' / 'limits.json').write_text('{"multipliers": {"big": Infinity, "small": 0.5}}', encoding='utf-8')
    assert main(base) == 3 and 'finite' in capsys.readouterr().err


def test_no_switch_penalty_flag_does_not_weaken_the_robustness_decision():
    rows = [dict(r, cached_input_tokens=2900) for r in rows_synth(n_main=0)]
    mult = {'big': 1.0, 'small': 0.5}
    assert run_rec(rows, tasks_for(40, 40), A(days=1), mult=mult)['policy'] is None  # penalty on: cold cache makes it worse
    d = run_rec(rows, tasks_for(40, 40), A(days=1, no_switch_penalty=True), mult=mult)
    assert d['in_sample']['change_pct'][2] < 0  # penalty off: it looks like a saving
    assert d['policy'] is not None and not d['recommended'] and any('no robust saving' in r for r in d['reasons'])


def test_failing_out_of_sample_robustness_blocks_recommended():
    d = run_rec(rows_synth(n_main=0) + late_aux(cached=2900), tasks_for(40, 40), HOLD)
    assert d['in_sample']['simulated_units'][2] < d['in_sample']['actual_units']  # fine in-sample
    assert d['out_of_sample']['calls_moved'] == 20 and d['out_of_sample']['simulated_units'][2] > d['out_of_sample']['actual_units']
    assert d['policy'] is not None and not d['recommended'] and any('no robust saving' in r for r in d['reasons'])


def test_write_never_clobbers_and_leaves_no_temp(tmp_path, monkeypatch):
    import os
    from tokenscope import route_recommend as rr
    from tokenscope.counterfactual import InputError
    policy = dict(name='recommended', rules=[dict(id='r', when=dict(kind='main'), route_to='small')], default=None)
    out = tmp_path / 'd' / 'p.json'
    out.parent.mkdir()
    tmp_path = out.parent  # every check below is on the target's own directory
    with monkeypatch.context() as m:
        m.setattr(os, 'link', lambda *a: (_ for _ in ()).throw(OSError('no hard links')))
        real_open = os.open
        m.setattr(os, 'open', lambda path, *a: (_ for _ in ()).throw(OSError('no create either')) if str(path) == str(out) else real_open(path, *a))
        with pytest.raises(OSError):
            rr._write(out, policy, False)
    assert list(tmp_path.iterdir()) == []  # failed write: no temp file, no policy file
    rr._write(out, policy, False)
    assert json.loads(out.read_text(encoding='utf-8')) == policy and [p.name for p in tmp_path.iterdir()] == ['p.json']
    link = tmp_path / 'link.json'
    try:
        os.symlink(tmp_path / 'nowhere.json', link)
    except (OSError, NotImplementedError):
        pytest.skip('symlinks not permitted here')
    with pytest.raises(InputError, match='exists'):
        rr._write(link, policy, False)
    assert not (tmp_path / 'nowhere.json').exists() and not list(tmp_path.glob('.route-policy-*'))


def test_help_renders():
    run = subprocess.run([sys.executable, '-m', 'tokenscope', 'route', 'recommend', '--help'], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0 and run.stderr == '' and '--quality-target' in run.stdout
