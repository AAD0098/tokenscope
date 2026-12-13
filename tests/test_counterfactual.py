import json

import pytest

from tokenscope import counterfactual as cf
from tokenscope import outcomes
from tokenscope.cli import main
from test_v2 import call, make_home  # noqa: F401  (make_home unused; call writes a ledger row)

MULT = {'big': 2.0, 'small': 0.5}
BAND = (0.75, 1.25)


def row(i, sid, model, inp=1000, out=100, read=0, write=0):
    return dict(profile='p', event_id=f'e{i}', kind='main', session_id=sid, started_at=1_000_000.0 + i, model=model,
                input_tokens=inp, cached_input_tokens=read, cache_write_tokens=write, output_tokens=out)


def world(n_big=40, pass_big=30, n_small=40, pass_small=28, labels=None):
    """n tasks per model, one call each: 1000 prompt + 100 output = 1500 units x multiplier (big 3000, small 750)."""
    rows, tasks, i = [], [], 0
    for model, n, ok in (('big', n_big, pass_big), ('small', n_small, pass_small)):
        for j in range(n):
            sid = f'{model}{j}'
            rows.append(row(i, sid, model))
            lab = labels(model, j) if labels else None
            tasks.append(outcomes._task(sid, j < ok, sid, labels=lab))
            i += 1
    return tasks, rows


def block(d, name):
    return next(b for b in d['targets'] if b['target'] == name)


def test_cost_hand_computed_with_band_and_cost_per_success():
    tasks, rows = world()
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND)
    b = block(d, 'small')
    assert b['actual']['per_task'] == 3000.0 and b['actual']['per_success'] == 4000.0  # 120000 / 30
    c = b['cost']
    assert (c['per_task_low'], c['per_task'], c['per_task_high']) == (562.5, 750.0, 937.5)  # 1500 x 0.5 x band
    assert c['change_vs_actual_pct'] == [-81.2, -75.0, -68.8]
    assert c['break_even_pass_rate'][1] == round(750 / 4000, 4)  # needs to pass 18.75% to cost no more per success
    q = b['quality']
    assert (q['target_passed'], q['target_tasks'], q['base_passed'], q['base_tasks']) == (28, 40, 30, 40)
    assert q['target_pass_rate'] == 0.7  # observed on the target's own tasks, not assumed
    ps = b['per_success']
    assert ps['point'] == round(750 / 0.7, 2) and ps['low'] < ps['point'] < ps['high']
    assert b['verdict'].startswith('cheaper per verified success')
    assert 'proxy' in d['label'] and d['confounds'] and d['assumptions']


def test_unpriced_target_is_unknown_never_one():
    tasks, rows = world()
    d = cf.compare(tasks, rows, {}, {'big': 2.0}, ['small'], 'big', BAND)
    b = block(d, 'small')
    assert b['cost'] is None and b['multiplier'] is None and 'unknown, not 1.0' in b['price_note']
    assert b['verdict'] == 'unknown: target has no price' and 'per_success' not in b


def test_no_recorded_tasks_on_target_gives_cost_only():
    tasks, rows = world(n_small=0)
    d = cf.compare(tasks, rows, {}, {**MULT, 'tiny': 0.1}, ['tiny'], 'big', BAND)
    b = block(d, 'tiny')
    assert b['cost']['per_task'] == 150.0
    assert b['quality']['target_tasks'] == 0 and b['quality']['target_pass_rate'] is None
    assert b['verdict'].startswith('cost only') and 'per_success' not in b


def test_small_samples_flagged_and_difference_withheld():
    tasks, rows = world(n_big=4, pass_big=4, n_small=3, pass_small=1)
    b = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND), 'small')
    assert b['quality']['small_sample'] is True and b['quality']['difference'] is None
    assert b['quality']['verdict'].startswith('too few tasks')


def test_difference_detects_a_clearly_worse_target():
    tasks, rows = world(n_big=100, pass_big=95, n_small=100, pass_small=40)
    q = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND), 'small')['quality']
    assert q['verdict'] == "pass rate lower than the base tasks'" and q['difference_ci95'][1] < 0


def test_same_model_for_from_and_to_is_refused():
    tasks, rows = world()
    with pytest.raises(cf.InputError):
        cf.compare(tasks, rows, {}, MULT, ['big'], 'big', BAND)


def test_cache_shares_are_kept_and_overlap_counted_once():
    # a base task whose single call was 800 read + 100 write of 1000: 100 uncached + 80 + 125 + 500 out = 805 x factor
    r = row(0, 's0', 'big', inp=1000, read=800, write=100)
    assert cf.units(r, 2.0) == 1610.0 and cf.units(r, 0.5) == 402.5
    assert cf.units(r, 2.0, 0.5) == 805.0  # token-volume ratio scales every part
    assert cf.units(r, 1.0, 1.0, cold=True) == 100 + 900 * 1.25 + 500  # reads become writes on a cold cache


def test_standardise_reweights_to_the_base_mix():
    mk = lambda ok, kind: dict(passed=ok, labels={'kind': kind})
    base = [mk(True, 'easy')] * 9 + [mk(False, 'easy')] + [mk(True, 'hard')] * 2 + [mk(False, 'hard')] * 8  # 90% / 20%
    to = [mk(True, 'easy')] * 2 + [mk(False, 'easy')] * 3 + [mk(True, 'hard')] * 5 + [mk(False, 'hard')]  # 40% / 83%: mostly hard
    s = cf._standardise(base, to, 'kind', 5)  # both strata kept; base mix is 10 easy + 10 hard
    assert (s['strata'], s['dropped_strata'], s['base_tasks']) == (2, 0, 20)
    assert round(s['p_to'], 4) == round(0.5 * 0.4 + 0.5 * 5 / 6, 4) and s['p_base'] == 0.55
    s = cf._standardise(base, to, 'kind', 6)  # `easy` has only 5 target tasks: dropped together with its base tasks
    assert (s['strata'], s['dropped_strata'], s['base_tasks']) == (1, 1, 10)
    assert s['p_base'] == 0.2 and round(s['p_to'], 4) == round(5 / 6, 4)
    assert cf._standardise(base, to, 'kind', 50) is None


def test_strata_adjustment_changes_the_comparison():
    # small only ever got the hard tasks: unadjusted it looks worse than big; within each type it is the same
    def lab(model, j):
        return {'type': 'easy' if (model == 'big' and j < 30) or (model == 'small' and j < 5) else 'hard'}
    tasks, rows = world(n_big=40, pass_big=0, n_small=40, pass_small=0, labels=lab)
    for t in tasks:  # easy always pass, hard pass half the time on either model
        t['passed'] = t['labels']['type'] == 'easy' or int(t['id'][-1]) % 2 == 0
    plain = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND), 'small')['quality']
    adj = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND, strata='type', min_stratum=5), 'small')['quality']
    assert plain['target_pass_rate'] < plain['base_pass_rate']  # the mix confound
    a = adj['adjustment']
    assert a['label'] == 'type' and a['strata_used'] == 2 and a['base_tasks_covered'] == 40
    assert abs(a['standardised_target_pass_rate'] - a['base_pass_rate_same_tasks']) < abs(plain['target_pass_rate'] - plain['base_pass_rate'])


def test_strata_with_no_overlap_reports_unadjusted():
    tasks, rows = world(labels=lambda m, j: {'who': m})
    q = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND, strata='who'), 'small')['quality']
    assert q['adjustment'].startswith('unavailable') and q['target_pass_rate'] == 0.7


def test_quality_target_uses_the_evidence_lower_bound():
    tasks, rows = world(n_big=100, pass_big=90, n_small=100, pass_small=90)
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND, quality_target=0.8)
    assert block(d, 'small')['quality']['meets_target'] == 'meets' and d['cheapest_meeting_target'] == 'small'
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND, quality_target=0.95)
    assert block(d, 'small')['quality']['meets_target'] == 'below' and d['cheapest_meeting_target'] is None


def test_parse_band_validation():
    assert cf.parse_band('0.5,2') == (0.5, 2.0)
    for bad in ('1,2,3', 'x', '1.5,2', '0.5,0.9', '0,1', '0.5,500', 'nan,1'):
        with pytest.raises(cf.InputError):
            cf.parse_band(bad)


def write_home(tmp_path, n=6):
    home = tmp_path / 'hermes'
    t = 1_700_000_000.0
    lines = []
    for model in ('big', 'small'):
        for j in range(n):
            sid = f'{model}{j}'
            call(home / 'tokenscope' / 'ledger.sqlite3', f'{model}{j}', sid, t, t + 1, 1000, out=100, model=model)
            t += 5
            lines.append(json.dumps(dict(id=sid, passed=j % 3 != 0, session_id=sid, labels={'type': 'a' if j < 3 else 'b'})))
    store = home / 'tokenscope' / 'outcomes.jsonl'
    store.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return home


def test_cli_json_and_text(tmp_path, capsys):
    home = write_home(tmp_path)
    assert main(['counterfactual', '--home', str(home), '--from', 'big', '--to', 'small', '--multipliers',
                 '{"big": 2, "small": 0.5}', '--json', '--strata', 'type', '--min-stratum', '2']) == 0
    d = json.loads(capsys.readouterr().out)
    b = block(d, 'small')
    assert d['schema'] == cf.SCHEMA and b['cost']['per_task'] == 750.0 and b['quality']['target_tasks'] == 6
    assert main(['counterfactual', '--home', str(home), '--multipliers', '{"big": 2, "small": 0.5}']) == 0
    out = capsys.readouterr().out
    assert 'ESTIMATE' in out and 'confounds not removed' in out and 'if on small' in out and 'if on big' in out


def test_cli_errors_exit_3_without_traceback(tmp_path, capsys):
    home = write_home(tmp_path)
    assert main(['counterfactual', '--home', str(home), '--token-ratio', '2,1']) == 3
    assert 'LOW <= 1 <= HIGH' in capsys.readouterr().err
    assert main(['counterfactual', '--home', str(tmp_path / 'none')]) == 3
    assert 'outcome store' in capsys.readouterr().err
    assert main(['counterfactual', '--home', str(home), '--results', str(tmp_path / 'x.jsonl'), '--since', '3']) == 3
    assert main(['counterfactual', '--home', str(home), '--from', 'big', '--to', 'big', '--multipliers', '{"big": 2}']) == 3


def test_unpriced_recorded_model_is_counted_and_warned():
    tasks, rows = world()
    d = cf.compare(tasks, rows, {}, {'small': 0.5}, ['small'], 'big', BAND)  # big has no multiplier: its recorded cost counts 1.0
    b = block(d, 'small')
    assert b['actual']['rows_with_assumed_multiplier'] == 40 and b['actual']['per_task'] == 1500.0
    assert 'WARNING: 40' in cf.render(d)


def test_unknown_usage_rows_are_left_out_and_cost_marked_lower_bound():
    tasks, rows = world(n_big=40, pass_big=30, n_small=40, pass_small=28)
    rows[0] = dict(rows[0], output_tokens=None)  # the first big task's only call: usage unknown, task unjoined
    rows.append(dict(row(999, 'big1', 'big'), output_tokens=None))  # a second, unknown call inside a joined task
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND)
    b = block(d, 'small')
    assert b['base_tasks'] == 39 and b['cost']['lower_bound'] is True and b['cost']['rows_repriced'] == 39
    assert 'lower bound' in cf.render(d)


def test_more_expensive_and_inconclusive_verdicts():
    tasks, rows = world(n_big=100, pass_big=90, n_small=100, pass_small=90)
    dear = cf.compare(tasks, rows, {}, {'big': 0.5, 'small': 2.0}, ['small'], 'big', BAND)
    assert block(dear, 'small')['verdict'].startswith('more expensive')
    close = cf.compare(tasks, rows, {}, {'big': 1.0, 'small': 1.0}, ['small'], 'big', BAND)
    assert block(close, 'small')['verdict'].startswith('inconclusive')


def test_zero_pass_rate_gives_unbounded_high_not_unknown():
    tasks, rows = world(n_big=40, pass_big=30, n_small=3, pass_small=0)
    b = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND), 'small')
    assert b['quality']['target_pass_rate'] == 0.0
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND)
    d['targets'][0]['per_success'] = dict(point=None, low=1.0, high=None, pass_rate_used=[0, 0, 0.1])
    assert 'unbounded' in cf.render(d)


def test_json_has_no_task_session_or_event_ids():
    tasks, rows = world()
    text = json.dumps(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND))
    assert not any(x in text for x in ('big0', 'small0', 'e0"', 'event_id', 'session_id'))


def test_strata_equalises_a_pure_mix_difference():
    def lab(model, j):
        return {'type': 'easy' if (model == 'big' and j < 30) or (model == 'small' and j < 5) else 'hard'}
    tasks, rows = world(n_big=40, pass_big=0, n_small=40, pass_small=0, labels=lab)
    for t in tasks:
        t['passed'] = t['labels']['type'] == 'easy' or int(t['id'][-1]) % 2 == 0
    q = block(cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND, strata='type', min_stratum=5), 'small')['quality']
    assert abs(q['adjustment']['standardised_target_pass_rate'] - q['adjustment']['base_pass_rate_same_tasks']) < 0.1


def test_same_name_is_refused_even_with_no_data_and_cli_limits(tmp_path, capsys):
    with pytest.raises(cf.InputError):
        cf.compare([], [], {}, MULT, ['x'], 'x', BAND)
    home = write_home(tmp_path)
    assert main(['counterfactual', '--home', str(home), '--resamples', '100001']) == 3
    assert 'limited to' in capsys.readouterr().err
    assert main(['counterfactual', '--home', str(home), '--to', 'bad name\n']) == 3
    assert 'plain identifier' in capsys.readouterr().err
    assert main(['counterfactual', '--home', str(home), '--results', str(tmp_path / 'x.jsonl'), '--since', '3']) == 3
    assert '--since filters the outcome store' in capsys.readouterr().err


def test_default_targets_skip_models_whose_name_overlaps_the_base():
    tasks, rows = world()
    rows = [dict(r, model='big-mini' if r['model'] == 'small' else r['model']) for r in rows]
    d = cf.compare(tasks, rows, {}, {**MULT, 'big-mini': 0.5}, None, 'big-mini', BAND)
    assert [b['target'] for b in d['targets']] == [] and d['skipped_name_overlaps_base'] == ['big']  # overlapping names are skipped, and said so
    assert 'skipped as default targets' in cf.render(d)


def test_unknown_price_note_is_valid_json_and_control_chars_are_not_echoed():
    tasks, rows = world()
    b = block(cf.compare(tasks, rows, {}, {'big': 2.0}, ['small'], 'big', BAND), 'small')
    assert "'{\"small\": <factor>}'" in b['price_note']
    evil = block(cf.compare(tasks, rows, {}, {'big': 2.0}, ["x'; echo hi; '"], 'big', BAND), "x'; echo hi; '")['price_note']
    assert "'\"'\"'" in evil  # a single quote in a model name is shell-escaped, so it cannot end the quoted string
    d = cf.compare(tasks, rows, {}, MULT, ['small'], 'big', BAND)
    d['targets'][0]['target'] = 'sm[31mall'
    assert '' not in cf.render(d)
