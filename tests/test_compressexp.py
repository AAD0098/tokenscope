import hashlib
import json
import sys

import pytest

from tokenscope import compressexp as cx
from tokenscope import outcomes
from tokenscope.cli import main

PY = sys.executable
SENTINEL = 'SENTINEL-c0mpress'
# pass only under arm 'full'; the arm reaches the child via TOKENSCOPE_ARM
BY_ARM = 'import os, sys; sys.exit(0 if os.environ["TOKENSCOPE_ARM"] == "full" else 1)'


def write(path, data):
    path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding='utf-8')
    return path


def exp_data(**kw):
    d = {'experiment': 'e1', 'suite': 'suite.json', 'baseline': 'full', 'blocks': 2,
         'arms': [{'label': 'full'}, {'label': 'prune', 'env': {'MY_PRUNE': '0.5'}, 'kind': 'prune'}]}
    return {**d, **kw}


def setup(tmp_path, tasks=None, **kw):
    tasks = tasks or [{'id': 'a', 'cmd': [PY, '-c', 'pass'], 'llm': False}]
    write(tmp_path / 'suite.json', {'suite': 's1', 'config': {'label': 'c'}, 'tasks': tasks})
    return write(tmp_path / 'exp.json', exp_data(**kw))


def cli(capsys, *args):
    code = main(['compress-experiment', *map(str, args)])
    out = capsys.readouterr()
    return code, out.out, out.err


# ---- validation ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('bad', [
    {'extra': 1}, {'baseline': 'nope'}, {'suite': '../suite.json'}, {'suite': '/abs/suite.json'}, {'suite': 'a\\..\\s.json'},
    {'arms': [{'label': 'full'}]}, {'arms': [{'label': 'full'}, {'label': 'full'}]},
    {'arms': [{'label': 'full'}, {'label': 'x', 'bogus': 1}]}, {'arms': [{'label': 'full'}, {'label': 'a b'}]},
    {'arms': [{'label': 'full'}, {'label': 'x', 'kind': 'magic'}]},
    {'arms': [{'label': 'full'}, {'label': 'x', 'env': {'TOKENSCOPE_ARM': 'y'}}]},
    {'arms': [{'label': 'full'}, {'label': 'x', 'env': {'K': 1}}]},
    {'blocks': 0}, {'blocks': True}, {'margin': 1.5}, {'cooldown_s': -1}, {'task_types': {'nosuch': 'code'}},
    {'experiment': 'a.b'},
])
def test_bad_experiment_exits_3(tmp_path, capsys, bad):
    p = setup(tmp_path)
    write(p, exp_data(**bad))
    code, _, err = cli(capsys, 'plan', p)
    assert code == 3 and 'tokenscope compress-experiment' in err


@pytest.mark.parametrize('text', ['{"experiment": "e", "experiment": "f"}', '{"blocks": NaN}', '[]', 'x'])
def test_duplicate_keys_nan_and_junk_refused(tmp_path, capsys, text):
    setup(tmp_path)
    assert cli(capsys, 'plan', write(tmp_path / 'exp.json', text))[0] == 3


def test_size_cap_and_env_case_clash(tmp_path, capsys):
    p = setup(tmp_path)
    p.write_bytes(b' ' * (cx.MAX_BYTES + 1))
    assert cli(capsys, 'plan', p)[0] == 3
    write(p, exp_data(arms=[{'label': 'full'}, {'label': 'x', 'env': {'Path': 'a', 'PATH': 'b'}}]))
    assert cli(capsys, 'plan', p)[0] == 3
    s = json.loads((tmp_path / 'suite.json').read_text())
    s['config']['env'] = {'Foo': '1'}
    write(tmp_path / 'suite.json', s)
    write(p, exp_data(arms=[{'label': 'full'}, {'label': 'x', 'env': {'FOO': 'b'}}]))
    assert cli(capsys, 'plan', p)[0] == 3


# ---- plan ------------------------------------------------------------------------------------------------------------

def test_plan_rotation_counts_and_untyped_warning(tmp_path, capsys):
    tasks = [{'id': 'a', 'cmd': [PY, '-c', 'pass'], 'repeats': 2}, {'id': 'b', 'cmd': [PY, '-c', 'pass'], 'llm': False}]
    p = setup(tmp_path, tasks, blocks=3, task_types={'a': 'code'})
    code, out, _ = cli(capsys, 'plan', p, '--home', tmp_path / 'h')
    assert code == 0
    assert 'block 0: full -> prune' in out and 'block 1: prune -> full' in out and 'block 2: full -> prune' in out
    assert '18 attempts in total, 12 of them LLM attempts' in out and 'spends model quota' in out
    assert "'untyped'" in out and "['b']" in out
    assert not (tmp_path / 'h').exists()  # nothing written
    three = cx.schedule(exp_data(blocks=3, arms=[{'label': x} for x in 'abc']))
    assert [s['arm'] for s in three if s['block'] == 1] == ['b', 'c', 'a']


# ---- run -------------------------------------------------------------------------------------------------------------

def test_run_refuses_llm_tasks_without_confirm(tmp_path, capsys):
    marker = tmp_path / 'ran'
    p = setup(tmp_path, [{'id': 'a', 'cmd': [PY, '-c', f'open({str(marker)!r}, "w")']}])
    code, _, err = cli(capsys, 'run', p, '--home', tmp_path / 'h')
    assert code == 3 and '--confirm-spend' in err and not marker.exists()
    assert cli(capsys, 'run', p, '--home', tmp_path / 'h', '--confirm-spend')[0] == 0 and marker.exists()


def test_arm_reaches_child_manifests_hold_no_env_values_and_resume(tmp_path, capsys):
    tasks = [{'id': 'a', 'cmd': [PY, '-c', BY_ARM], 'llm': False}]
    p = setup(tmp_path, tasks, task_types={'a': 'code'}, arms=[{'label': 'full'}, {'label': 'prune', 'env': {'SECRET_K': SENTINEL}}])
    home = tmp_path / 'h'
    code, out, err = cli(capsys, 'run', p, '--home', home)
    assert code == 0, err
    ev_dir = home / 'tokenscope' / 'eval'
    got = {f.stem: json.loads(f.read_text())['attempts'][0]['passed'] for f in ev_dir.glob('*.json')}
    assert got == {'e1.full.b0': True, 'e1.prune.b0': False, 'e1.prune.b1': False, 'e1.full.b1': True}
    m = json.loads((home / 'tokenscope' / 'compress' / 'e1.json').read_text())
    assert m['schema'] == 'tokenscope.compress.v1' and set(m['runs'].values()) == {'complete'} and m['status'] == 'complete'
    assert len(m['experiment_sha256']) == 64 and len(m['suite_sha256']) == 64
    assert len(m['arms'][1]['env']['SECRET_K']) == 64
    for f in home.rglob('*'):
        if f.is_file():
            assert SENTINEL not in f.read_text(encoding='utf-8', errors='ignore'), f
    # resume: everything is complete, nothing re-runs
    code, out, _ = cli(capsys, 'run', p, '--home', home)
    assert code == 0 and out.count('already complete') == 4
    # drop one eval manifest: only that arm-block re-runs? its outcomes exist, so it is refused loudly (never double-counted)
    (ev_dir / 'e1.full.b1.json').unlink()
    code, _, err = cli(capsys, 'run', p, '--home', home)
    assert code == 3 and 'already exists' in err
    # restart needs --force, and starts new run ids while keeping the old runs
    assert cli(capsys, 'run', p, '--home', home, '--restart')[0] == 3
    assert cli(capsys, 'run', p, '--home', home, '--restart', '--force')[0] == 0
    assert (ev_dir / 'e1.full.b0.r1.json').exists() and (ev_dir / 'e1.prune.b0.json').exists()
    # editing the experiment file blocks a plain resume
    write(p, exp_data(blocks=3, task_types={'a': 'code'}))
    assert cli(capsys, 'run', p, '--home', home)[0] == 3


def rehash(p, home):
    """Point the experiment manifest at the current experiment file, as if it had been written by a run of that file."""
    mp = home / 'tokenscope' / 'compress' / 'e1.json'
    m = json.loads(mp.read_text())
    m['experiment_sha256'] = hashlib.sha256(p.read_bytes()).hexdigest()
    mp.write_text(json.dumps(m))


def test_resume_refuses_when_eval_manifest_env_label_or_suite_differs(tmp_path, capsys):
    tasks = [{'id': 'a', 'cmd': [PY, '-c', 'pass'], 'llm': False}]
    p = setup(tmp_path, tasks, arms=[{'label': 'full'}, {'label': 'prune', 'env': {'K': 'v1'}}])
    home = tmp_path / 'h'
    suite_bytes = (tmp_path / 'suite.json').read_bytes()
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    code, out, _ = cli(capsys, 'run', p, '--home', home)
    assert code == 0 and out.count('already complete') == 4  # untampered: all skipped
    mp = home / 'tokenscope' / 'eval' / 'e1.prune.b0.json'
    good = mp.read_text()
    m = json.loads(good)
    assert set(m['env']) == {'K', 'TOKENSCOPE_ARM'}
    for field, value in (('env', {**m['env'], 'K': '0' * 64}), ('env', {'TOKENSCOPE_ARM': m['env']['TOKENSCOPE_ARM']}),
                         ('label', 'other'), ('suite_sha256', '2' * 64)):
        mp.write_text(json.dumps({**m, field: value}))  # suite file and experiment file bytes never change
        code, out, err = cli(capsys, 'run', p, '--home', home)
        assert code == 3 and 'different suite, arm label or environment' in err and 'prune.b0: already complete' not in out, field
    assert (tmp_path / 'suite.json').read_bytes() == suite_bytes
    mp.write_text(good)
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    mp.write_text(json.dumps({k: v for k, v in m.items() if k != 'env'}))  # unreadable for the comparison
    code, _, err = cli(capsys, 'run', p, '--home', home)
    assert code == 3 and 'tokenscope compress-experiment' in err


def test_eval_done_unreadable_manifest_is_exp_error(tmp_path, monkeypatch):
    home = tmp_path / 'h'
    (home / 'tokenscope' / 'eval').mkdir(parents=True)
    (home / 'tokenscope' / 'eval' / 'r1.json').write_text('{}')
    monkeypatch.setattr(cx.ev, 'load_manifest', lambda h, r: {'suite_sha256': 'x', 'env': {}})  # no 'label'
    with pytest.raises(cx.ExpError, match='r1: unreadable eval manifest'):
        cx._eval_done(home, 'r1', 'x', 'full', {})


def test_run_errors_are_not_mapped_to_malformed_manifest(tmp_path, monkeypatch):
    p = setup(tmp_path)

    def boom(*a, **k):
        raise KeyError('bug')

    monkeypatch.setattr(cx, 'run_experiment', boom)
    with pytest.raises(KeyError):
        main(['compress-experiment', 'run', str(p), '--home', str(tmp_path / 'h')])


def test_eval_manifests_without_experiment_manifest_need_force(tmp_path, capsys):
    p = setup(tmp_path)
    home = tmp_path / 'h'
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    (home / 'tokenscope' / 'compress' / 'e1.json').unlink()
    code, out, err = cli(capsys, 'run', p, '--home', home)
    assert code == 3 and '--force' in err and 'prune.b0: already complete' not in out
    assert cli(capsys, 'run', p, '--home', home, '--force')[0] == 0
    assert (home / 'tokenscope' / 'eval' / 'e1.full.b0.r1.json').exists()
    assert json.loads((home / 'tokenscope' / 'compress' / 'e1.json').read_text())['generation'] == 1


def test_force_generation_skips_run_ids_that_own_outcomes(tmp_path, capsys):
    p = setup(tmp_path)
    home = tmp_path / 'h'
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    (home / 'tokenscope' / 'compress' / 'e1.json').unlink()
    outcomes.record_outcome(home, 'e1.full.b0.r1.a.1', True, kind='eval', labels={'run': 'e1.full.b0.r1'})  # crashed, no manifest
    assert cli(capsys, 'run', p, '--home', home, '--force')[0] == 0
    assert json.loads((home / 'tokenscope' / 'compress' / 'e1.json').read_text())['generation'] == 2
    assert (home / 'tokenscope' / 'eval' / 'e1.full.b0.r2.json').exists()


def test_case_clash_with_tokenscope_arm_and_run_suite_validates_extra_env(tmp_path, capsys):
    p = setup(tmp_path)
    s = json.loads((tmp_path / 'suite.json').read_text())
    for name in ('tokenscope_arm', 'TOKENSCOPE_ARM'):
        s['config']['env'] = {name: 'x'}
        write(tmp_path / 'suite.json', s)
        assert cli(capsys, 'plan', p)[0] == 3
    s['config']['env'] = {'Foo': '1'}
    write(tmp_path / 'suite.json', s)
    from tokenscope import evalharness as ev
    for bad in ({'FOO': 'x'}, {'K': 'a\0b'}, {'bad name': 'x'}, {'K': 1}):
        with pytest.raises(ev.SuiteError):
            ev.run_suite(tmp_path / 'h', tmp_path / 'suite.json', extra_env=bad)
    assert not (tmp_path / 'h').exists()  # refused before anything ran


def test_default_blocks_and_balance_warning(tmp_path, capsys):
    p = setup(tmp_path)
    d = exp_data()
    del d['blocks']
    write(p, d)
    code, out, _ = cli(capsys, 'plan', p)
    assert code == 0 and 'block 3:' in out and 'block 4:' not in out and 'not a multiple' not in out
    write(p, exp_data(blocks=3))
    assert 'warning: blocks (3) is not a multiple of the number of arms (2)' in cli(capsys, 'plan', p)[1]


def test_list(tmp_path, capsys):
    home = tmp_path / 'h'
    assert 'no compress experiments' in cli(capsys, 'list', '--home', home)[1]
    cli(capsys, 'run', setup(tmp_path), '--home', home)
    code, out, _ = cli(capsys, 'list', '--home', home, '--json')
    assert code == 0 and json.loads(out)[0]['experiment'] == 'e1' and json.loads(out)[0]['status'] == 'complete'


def test_end_to_end_report_from_stub_run(tmp_path, capsys):
    tasks = [{'id': f't{i}', 'cmd': [PY, '-c', BY_ARM], 'llm': False} for i in range(10)]
    p = setup(tmp_path, tasks, task_types={t['id']: 'code' for t in tasks}, blocks=3)
    home = tmp_path / 'h'
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    code, out, _ = cli(capsys, 'report', 'e1', '--home', home, '--json', '--resamples', 200)
    r = json.loads(out)
    c = r['comparisons'][0]
    assert code == 0 and c['verdict'] == 'quality cost detected' and c['quality_difference'] == -1.0
    assert r['recommendations'] == {'code': None}


# ---- report on synthetic manifests -----------------------------------------------------------------------------------

def synth(home, spec, tasks, types, blocks=3, margin=0.2, name='x1'):
    """spec: arm -> (pass_fn(task_index, block) -> bool, cost). cost is a number, None (unknown) or a function of the
    task index returning a number or None. Writes the experiment manifest and eval manifests directly."""
    arms = list(spec)
    sched = [dict(block=b, arm=a, run_id=f'{name}.{a}.b{b}') for b in range(blocks) for a in arms]
    m = dict(schema=cx.SCHEMA, experiment=name, experiment_sha256='0' * 64, suite_sha256='1' * 64, generation=0, baseline=arms[0],
             margin=margin, blocks=blocks, cooldown_s=0, task_types=types, arms=[dict(label=a, kind='other', env={}) for a in arms],
             schedule=sched, runs={s['run_id']: 'complete' for s in sched}, status='complete', started='t')
    (home / 'tokenscope' / 'compress').mkdir(parents=True, exist_ok=True)
    (home / 'tokenscope' / 'compress' / f'{name}.json').write_text(json.dumps(m), encoding='utf-8')
    (home / 'tokenscope' / 'eval').mkdir(parents=True, exist_ok=True)
    for s in sched:
        fn, cost = spec[s['arm']]
        atts = []
        for i, t in enumerate(tasks):
            w = cost(i) if callable(cost) else cost
            c = dict(status='known', weighted=w + i * 0.01, ttfc_s=[]) if w is not None else dict(status='unknown', weighted=None, ttfc_s=[])
            atts.append(dict(task=t, attempt=1, passed=fn(i, s['block']), reason='x', started_at=1.0, ended_at=2.0, cost=c))
        r = dict(version=1, run_id=s['run_id'], suite='s', suite_sha256='1' * 64, label=s['arm'], env={'TOKENSCOPE_ARM': hashlib.sha256(s['arm'].encode()).hexdigest()}, started_at=1.0,
                 ended_at=2.0, started='t', ended='u', attempts=atts)
        (home / 'tokenscope' / 'eval' / f"{s['run_id']}.json").write_text(json.dumps(r), encoding='utf-8')


TASKS = [f't{i}' for i in range(12)]
TYPES = {t: 'code' for t in TASKS}
SAME = lambda i, b: True  # noqa: E731


def rep(tmp_path, spec, tasks=TASKS, types=TYPES, **kw):
    home = tmp_path / 'h'
    synth(home, spec, tasks, types, **kw)
    return cx.report(home, 'x1', resamples=300)


def only(r, arm='b', t='code'):
    return next(c for c in r['comparisons'] if c['arm'] == arm and c['task_type'] == t)


def test_lower_pass_rate_is_quality_cost_detected(tmp_path):
    r = rep(tmp_path, {'a': (SAME, 10.0), 'b': (lambda i, b: i >= 6, 5.0)})
    c = only(r)
    assert c['verdict'] == 'quality cost detected' and c['quality_difference'] == -0.5 and c['base_only_pass'] == 18
    assert r['recommendations']['code'] is None  # cheaper but worse: never recommended


def test_equal_quality_lower_cost_recommended_for_that_type_only(tmp_path):
    types = {**TYPES, 't10': 'chat', 't11': 'chat'}
    # type 'chat' has only 2 tasks: too little data; and code has 10
    r = rep(tmp_path, {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, types=types)
    c = only(r)
    assert c['verdict'] == 'non-inferior within margin' and c['cost_change']['interval95'][1] < 0
    assert (c['cost_change']['known_pairs'], c['cost_change']['total_pairs']) == (30, 30)
    assert r['recommendations']['code'] == {'arm': 'b', 'eligible': ['b']}
    assert only(r, t='chat')['verdict'] == 'too little data' and r['recommendations']['chat'] is None
    assert 'no recommendation for chat' in cx.render(r) and 'recommendation for code: b' in cx.render(r)


def test_zero_discordance_is_not_enough_with_little_data_or_tight_margin(tmp_path):
    few = TASKS[:5]
    r = rep(tmp_path / 'few', {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, tasks=few, types={t: 'code' for t in few}, blocks=3)
    assert only(r)['verdict'] == 'too little data' and r['recommendations']['code'] is None
    # 12 tasks x 3 blocks, no discordance at all: the Newcombe side of the hull is still wider than a 0.05 margin
    r = rep(tmp_path / 'tight', {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, margin=0.05)
    c = only(r)
    assert c['verdict'] == 'inconclusive' and c['interval95'][0] < -0.05 and r['recommendations']['code'] is None
    # 12 tasks but 2 blocks = 24 paired attempts < 30
    r = rep(tmp_path / 'short', {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, blocks=2)
    assert only(r)['verdict'] == 'too little data'


def test_newcombe_paired_matches_hand_values():
    lo, hi = cx._newcombe_paired(10, 0, 0, 0)  # all pass in both arms
    assert hi == pytest.approx(0.2775, abs=1e-3) and lo == pytest.approx(-0.2775, abs=1e-3)
    lo, hi = cx._newcombe_paired(0, 0, 0, 10)
    assert lo < 0 < hi
    lo, hi = cx._newcombe_paired(0, 0, 10, 0)  # arm fails everything the baseline passes
    assert hi < 0 and lo >= -1


def test_sparse_known_cost_blocks_recommendation(tmp_path):
    r = rep(tmp_path / 'sparse', {'a': (SAME, 10.0), 'b': (SAME, lambda i: 5.0 if i < 8 else None)})
    c = only(r)
    assert c['verdict'] == 'non-inferior within margin' and c['cost_change']['eligible'] is False
    assert (c['cost_change']['known_tasks'], c['cost_change']['total_tasks']) == (8, 12)
    assert r['recommendations']['code'] is None and '8/12 tasks' in cx.render(r)
    r = rep(tmp_path / 'enough', {'a': (SAME, 10.0), 'b': (SAME, lambda i: 5.0 if i < 10 else None)})
    assert only(r)['cost_change']['eligible'] and r['recommendations']['code']['arm'] == 'b'  # 10/12 tasks = 83%


def test_unknown_cost_blocks_recommendation(tmp_path):
    r = rep(tmp_path, {'a': (SAME, 10.0), 'b': (lambda i, b: not (i == 0 and b == 0), None)})
    c = only(r)
    assert c['cost_change'] is None and not c['recommended'] and r['recommendations']['code'] is None
    assert r['arms']['b']['types']['code']['cost_unknown_attempts'] == 36


def test_zero_passes_cost_per_success_undefined(tmp_path):
    r = rep(tmp_path, {'a': (SAME, 10.0), 'b': (lambda i, b: False, 5.0)})
    cell = r['arms']['b']['types']['code']
    assert cell['passes'] == 0 and cell['cost_per_success'] is None and cell['cost_per_attempt'] is not None
    assert r['arms']['a']['types']['code']['cost_per_success'] == pytest.approx(10.055, abs=1e-3)
    assert 'cost/success undefined' in cx.render(r)


def test_json_schema_keys_missing_and_invalid_runs_and_determinism(tmp_path):
    home = tmp_path / 'h'
    synth(home, {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, TASKS, TYPES)
    ed = home / 'tokenscope' / 'eval'
    (ed / 'x1.b.b1.json').unlink()
    bad = json.loads((ed / 'x1.b.b2.json').read_text())
    bad['suite_sha256'] = '2' * 64
    (ed / 'x1.b.b2.json').write_text(json.dumps(bad))
    r = cx.report(home, 'x1', resamples=300)
    assert set(r) == {'schema', 'label', 'experiment', 'baseline', 'margin', 'resamples', 'seed', 'status', 'missing_runs',
                      'invalid_runs', 'arms', 'comparisons', 'recommendations', 'caveats'}
    assert r['schema'] == 'tokenscope.compress.v1' and r['missing_runs'] == ['x1.b.b1']
    assert [i['run_id'] for i in r['invalid_runs']] == ['x1.b.b2']
    assert only(r)['paired_attempts'] == 12  # only block 0 pairs
    assert r['arms']['b']['types']['code']['attempts'] == 12 and r['arms']['a']['types']['code']['attempts'] == 36
    text = cx.render(r)
    assert 'invalid eval runs' in text and 'include attempts that are unpaired' in text
    assert 'paired association, not proof' in r['label'] and any('cannot verify' in c for c in r['caveats'])
    assert r == cx.report(home, 'x1', resamples=300)
    assert {'paired_tasks', 'both_pass', 'arm_only_pass', 'base_only_pass', 'quality_difference', 'interval95', 'cost_change',
            'verdict'} <= set(only(r))
    bad['suite_sha256'], bad['label'] = '1' * 64, 'zzz'  # wrong label is invalid too
    (ed / 'x1.b.b2.json').write_text(json.dumps(bad))
    assert [i['run_id'] for i in cx.report(home, 'x1', resamples=300)['invalid_runs']] == ['x1.b.b2']


def test_report_bad_input_exits_3(tmp_path, capsys):
    code, _, err = cli(capsys, 'report', 'nosuch', '--home', tmp_path / 'h')
    assert code == 3 and 'no readable experiment manifest' in err
    assert cli(capsys, 'report', '../x', '--home', tmp_path / 'h')[0] == 3
    home = tmp_path / 'h'
    synth(home, {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, TASKS, TYPES)
    for n in ('99', '100001', '0', '-5'):
        code, _, err = cli(capsys, 'report', 'x1', '--home', home, '--resamples', n)
        assert code == 3 and '--resamples' in err
    assert cli(capsys, 'report', 'x1', '--home', home, '--resamples', '100')[0] == 0
    p = home / 'tokenscope' / 'compress' / 'x1.json'
    m = json.loads(p.read_text())
    del m['baseline']  # passes load_manifest, breaks the report
    p.write_text(json.dumps(m))
    code, _, err = cli(capsys, 'report', 'x1', '--home', home)
    assert code == 3 and 'malformed' in err and 'Traceback' not in err
    m['baseline'] = 'a'
    m['arms'] = [{'label': 'a'}, {'label': 'b'}]  # no 'kind'
    p.write_text(json.dumps(m))
    assert cli(capsys, 'report', 'x1', '--home', home)[0] == 3


def test_cost_gate_counts_pairs_not_only_tasks(tmp_path):
    # 12 tasks x 3 blocks; the arm's cost is unknown in blocks 1 and 2: every task has a known pair, but only 12/36 pairs do
    home = tmp_path / 'h'
    synth(home, {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, TASKS, TYPES)
    ed = home / 'tokenscope' / 'eval'
    for b in (1, 2):
        f = ed / f'x1.b.b{b}.json'
        r = json.loads(f.read_text())
        for a in r['attempts']:
            a['cost'] = dict(status='unknown', weighted=None, ttfc_s=[], reason='x')
        f.write_text(json.dumps(r))
    r = cx.report(home, 'x1', resamples=300)
    cc = only(r)['cost_change']
    assert (cc['known_tasks'], cc['total_tasks'], cc['known_pairs'], cc['total_pairs']) == (12, 12, 12, 36)
    assert cc['eligible'] is False and r['recommendations']['code'] is None


def test_report_marks_run_invalid_when_env_hashes_or_arm_hash_differ(tmp_path):
    home = tmp_path / 'h'
    synth(home, {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, TASKS, TYPES)
    mp = home / 'tokenscope' / 'compress' / 'x1.json'
    m = json.loads(mp.read_text())
    m['arms'][1]['env'] = {'K': hashlib.sha256(b'v').hexdigest()}  # the arm was supposed to set K, the eval runs did not
    mp.write_text(json.dumps(m))
    r = cx.report(home, 'x1', resamples=100)
    assert sorted(i['run_id'] for i in r['invalid_runs']) == ['x1.b.b0', 'x1.b.b1', 'x1.b.b2']
    m['arms'][1]['env'] = {}
    mp.write_text(json.dumps(m))
    f = home / 'tokenscope' / 'eval' / 'x1.b.b0.json'
    e = json.loads(f.read_text())
    e['env']['TOKENSCOPE_ARM'] = '0' * 64
    f.write_text(json.dumps(e))
    assert [i['run_id'] for i in cx.report(home, 'x1', resamples=100)['invalid_runs']] == ['x1.b.b0']


def test_plan_states_minimum_pairs_and_default_margin_can_recommend(tmp_path, capsys):
    p = setup(tmp_path)
    out = cli(capsys, 'plan', p)[1]
    n = cx.min_pairs(0.05)
    assert n == 73 and f'about {n} paired attempts per arm' in out and 'margin 0.05' in out
    assert cx.min_pairs(0.2) < n
    # at the default margin 0.05, 12 tasks x 8 blocks = 96 pairs, no discordance: non-inferior and cheaper -> recommended
    r = rep(tmp_path / 'big', {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, blocks=8, margin=0.05)
    assert only(r)['paired_attempts'] == 96 and only(r)['verdict'] == 'non-inferior within margin'
    assert r['recommendations']['code'] == {'arm': 'b', 'eligible': ['b']}
    r = rep(tmp_path / 'edge', {'a': (SAME, 10.0), 'b': (SAME, 5.0)}, blocks=6, margin=0.05)  # 72 pairs < 73
    assert only(r)['verdict'] == 'inconclusive'


def test_compare_returns_early_without_pairs():
    c = cx._compare({}, 0.05, 0, 100, 'x')
    assert c['verdict'] == 'too little data' and c['quality_difference'] is None and c['paired_attempts'] == 0


def test_run_children_never_see_yolo_mode_and_an_arm_cannot_set_it(tmp_path, capsys, monkeypatch):
    """Catalog rule 12: a Hermes started by an arm's command still asks for approval."""
    monkeypatch.setenv('HERMES_YOLO_MODE', '1')
    code = 'import os, sys; sys.exit(0 if "HERMES_YOLO_MODE" not in os.environ else 1)'
    p = setup(tmp_path, [{'id': 'a', 'cmd': [PY, '-c', code], 'llm': False}], task_types={'a': 'code'}, blocks=1)
    home = tmp_path / 'h'
    assert cli(capsys, 'run', p, '--home', home)[0] == 0
    got = [json.loads(f.read_text())['attempts'][0]['passed'] for f in (home / 'tokenscope' / 'eval').glob('*.json')]
    assert got == [True, True]
    bad = setup(tmp_path, arms=[{'label': 'full'}, {'label': 'x', 'env': {'HERMES_YOLO_MODE': '1'}}])
    assert cli(capsys, 'run', bad, '--home', tmp_path / 'h2')[0] == 3
