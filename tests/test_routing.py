import json

import pytest

from tokenscope import routing as rt
from tokenscope.cli import main
from test_v2 import call

MULT = {'big': 2.0, 'small': 0.5}
T0 = 1_000_000.0


def row(i, sid, model, kind='main', inp=1000, out=100, read=0, write=0, aux=None, t=None):
    return dict(profile='p', event_id=f'e{i}', kind=kind, session_id=sid, started_at=T0 + i if t is None else t, model=model,
                input_tokens=inp, cached_input_tokens=read, cache_write_tokens=write, output_tokens=out, aux_task=aux)


def pol(rules, default=None):
    return rt.parse_policy(dict(name='t', rules=rules, default=default))


def sim(rows, policy, **kw):
    return rt.simulate(rows, {}, MULT, policy, **kw)


def test_aux_to_small_hand_computed_with_band():
    rows = [row(0, 's', 'big'), row(1, 's', 'big', kind='auxiliary', aux='compression', inp=2000, out=0),
            row(2, 's', 'big', kind='auxiliary', aux='title', inp=200, out=20)]
    d = sim(rows, pol([dict(id='aux', when=dict(kind='auxiliary'), route_to='small')]))
    # actual: 1500*2 + 2000*2 + (200+100)*2 = 3000 + 4000 + 600; aux at small: 2000*.5 + 300*.5 = 1150
    assert d['actual_units'] == 7600.0 and d['simulated_units'][1] == 3000 + 1150
    assert d['calls_moved'] == 2 and d['switch_penalty_units'] == 0  # auxiliary calls have no session cache to lose
    assert d['simulated_units'][0] == 3000 + 1150 * 0.75 and d['simulated_units'][2] == 3000 + 1150 * 1.25
    assert d['change_pct'][1] == round((4150 / 7600 - 1) * 100, 1)
    assert d['rules'][0]['calls_moved'] == 2 and d['routed_models']['small']['calls'] == 2


def test_first_matching_rule_wins_then_default_then_unchanged():
    rows = [row(0, 's', 'big', kind='auxiliary', aux='title', inp=100, out=0), row(1, 's', 'big', inp=100, out=0)]
    p = pol([dict(id='a', when=dict(aux_task='title'), route_to='small'),
             dict(id='b', when=dict(kind='auxiliary'), route_to='tiny')], default=None)
    d = rt.simulate(rows, {}, {**MULT, 'tiny': 0.1}, p)
    assert [r['rule'] for r in d['rules']] == ['a'] and d['calls_moved'] == 1  # main call: no rule, no default: as recorded
    d = sim(rows, pol([dict(id='a', when=dict(aux_task='title'), route_to='small')], default='small'))
    assert d['calls_moved'] == 2 and {r['rule'] for r in d['rules']} == {'a', 'default'}


def test_already_on_target_model_is_unchanged():
    d = sim([row(0, 's', 'small')], pol([dict(when=dict(kind='main'), route_to='small')]))
    assert d['calls_moved'] == 0 and d['simulated_units'][1] == d['actual_units']


def test_switch_penalty_charges_cache_reads_as_writes_and_can_be_turned_off():
    # first call is cache-cold, second reads 900 of 1000: moved to small mid-session it cannot read big's cache
    rows = [row(0, 's', 'big', read=0, write=0), row(1, 's', 'big', read=900, write=0)]
    p = pol([dict(when=dict(kind='main', call_index_gte=1), route_to='small')])
    d = sim(rows, p)
    plain = (100 + 900 * 0.1 + 500) * 0.5
    cold = (100 + 900 * 1.25 + 500) * 0.5
    assert d['switch_penalty_units'] == cold - plain and d['simulated_units'][1] == 1500 * 2 + cold
    d = sim(rows, p, switch_penalty=False)
    assert d['switch_penalty_units'] == 0 and d['simulated_units'][1] == 3000 + plain
    # every later call of the session is already on small: no second penalty
    rows.append(row(2, 's', 'big', read=900))
    d = sim(rows, p)
    assert d['switch_penalty_units'] == cold - plain + 0  # call 2 follows call 1 (now small): same model, reads kept


def test_call_index_counts_from_session_start_even_outside_the_window():
    rows = [row(0, 's', 'big', t=T0), row(1, 's', 'big', t=T0 + 10), row(2, 's', 'big', t=T0 + 20)]
    p = pol([dict(when=dict(kind='main', call_index_gte=2), route_to='small')])
    d = sim(rows, p, since=T0 + 15)  # only call 2 is priced, but it is the third call of the session
    assert d['calls_priced'] == 1 and d['calls_moved'] == 1
    d = sim(rows, pol([dict(when=dict(kind='main', call_index_lt=2), route_to='small')]), since=T0 + 15)
    assert d['calls_moved'] == 0


def test_input_size_and_profile_and_model_conditions():
    rows = [row(0, 's', 'big', inp=500), row(1, 's', 'big', inp=5000), dict(row(2, 's', 'big', inp=50), profile='q')]
    d = sim(rows, pol([dict(when=dict(input_tokens_lt=1000, profile='p'), route_to='small')]))
    assert d['calls_moved'] == 1
    d = sim(rows, pol([dict(when=dict(model=['big'], input_tokens_gte=1000), route_to='small')]))
    assert d['calls_moved'] == 1 and d['rules'][0]['actual_units'] == (5000 + 500) * 2.0


def test_unknown_usage_is_left_out_not_zero_and_unpriced_target_refused():
    rows = [row(0, 's', 'big'), dict(row(1, 's', 'big'), output_tokens=None)]
    d = sim(rows, pol([dict(when=dict(kind='main'), route_to='small')]))
    assert d['calls_priced'] == 1 and d['calls_unknown_usage_left_out'] == 1
    with pytest.raises(rt.PolicyError, match='no multiplier'):
        sim(rows, pol([dict(when=dict(kind='main'), route_to='nope')]))


def test_unconfigured_recorded_model_is_counted_as_assumed():
    d = sim([row(0, 's', 'mystery')], pol([dict(when=dict(kind='main'), route_to='small')]))
    assert d['actual_assumed_multiplier_calls'] == 1


@pytest.mark.parametrize('field', ['output_tokens', 'duration', 'latency_ms', 'error', 'cost', 'outcome', 'reasoning_tokens',
                                   'finish_reason', 'cache_read', 'status', 'passed', 'score'])
def test_policy_cannot_use_information_unknown_before_the_call(field):
    with pytest.raises(rt.PolicyError, match='not known before the call'):
        pol([dict(when={field: 1}, route_to='small')])


@pytest.mark.parametrize('bad', [
    [], 'x', dict(rules=[]), dict(rules=[dict(when=dict(kind='main'))]), dict(rules=[dict(when={}, route_to='a')]),
    dict(rules=[dict(when=dict(kind='both'), route_to='a')]), dict(rules=[dict(when=dict(call_index_lt=1), route_to='a')]),
    dict(rules=[dict(when=dict(kind='main', call_index_lt=-1), route_to='a')]),
    dict(rules=[dict(when=dict(kind='main', call_index_lt=True), route_to='a')]),
    dict(rules=[dict(when=dict(kind='main'), route_to='bad name!')]), dict(rules=[dict(when=dict(kind='main'), route_to='a', x=1)]),
    dict(rules=[dict(id='default', when=dict(kind='main'), route_to='a')]), dict(rules=[dict(when=dict(kind='main'), route_to='a')], z=1),
    dict(rules=[dict(id='a', when=dict(kind='main'), route_to='a')] * 2), dict(rules=[dict(when=dict(aux_task=[]), route_to='a')]),
])
def test_bad_policies_are_rejected(bad):
    with pytest.raises(rt.PolicyError):
        rt.parse_policy(bad)


def test_load_policy_errors(tmp_path):
    for content in (b'{', b'\xff\xfe', b'[' * 100_000):
        f = tmp_path / 'p.json'
        f.write_bytes(content)
        with pytest.raises(rt.PolicyError):
            rt.load_policy(f)
    with pytest.raises(rt.PolicyError, match='cannot read'):
        rt.load_policy(tmp_path / 'missing.json')
    big = tmp_path / 'big.json'
    big.write_bytes(b' ' * (rt.MAX_POLICY_BYTES + 1))
    with pytest.raises(rt.PolicyError, match='larger'):
        rt.load_policy(big)


def test_quality_evidence_is_observed_not_simulated_and_gate_says_so():
    from tokenscope import outcomes
    rows = [row(i, f's{i}', 'small') for i in range(40)]
    tasks = [outcomes._task(f's{i}', i < 36, f's{i}') for i in range(40)]
    q = rt.quality_evidence(tasks, rows, {}, MULT, ['small'], 0.7)
    assert q['by_model']['small']['passed'] == 36 and q['by_model']['small']['verdict'] == 'meets target' and q['gate'] == 'verified'
    assert rt.quality_evidence(tasks, rows, {}, MULT, ['small'], None)['gate'].startswith('not verified')
    assert rt.quality_evidence(tasks, rows, {}, MULT, ['small', 'big'], 0.7)['gate'] == 'not verified'  # big has no tasks
    assert rt.quality_evidence([], rows, {}, MULT, ['small'], 0.7)['gate'] == 'no outcome data'


def write_home(tmp_path):
    import time
    home = tmp_path / 'hermes'
    t = time.time() - 3600
    for j in range(4):
        call(home / 'tokenscope' / 'ledger.sqlite3', f'm{j}', f's{j}', t, t + 1, 1000, out=100, model='big')
        t += 10
    return home


def test_cli_json_text_and_errors(tmp_path, capsys):
    home = write_home(tmp_path)
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(dict(name='cheap', rules=[dict(id='all', when=dict(kind='main'), route_to='small')])), encoding='utf-8')
    base = ['route', 'simulate', str(policy), '--home', str(home), '--multipliers', '{"big": 2, "small": 0.5}']
    assert main([*base, '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['schema'] == rt.SCHEMA and d['calls_moved'] == 4 and d['quality']['gate'] == 'no outcome data'
    assert main(base) == 0
    out = capsys.readouterr().out
    assert 'SIMULATION' in out and 'quality gate: NO OUTCOME DATA' in out and 'caveats:' in out
    assert main(['route', 'simulate', str(policy), '--home', str(home)]) == 3  # small has no multiplier
    assert 'no multiplier' in capsys.readouterr().err
    assert main(['route', 'simulate', str(tmp_path / 'none.json'), '--home', str(home)]) == 3
    assert 'cannot read' in capsys.readouterr().err


def test_returning_to_the_recorded_model_after_a_moved_call_pays_the_penalty():
    # doc example: first calls go to small, then the session is back on big, whose cache never saw the moved turns
    rows = [row(0, 's', 'big'), row(1, 's', 'big', read=900), row(2, 's', 'big', read=900)]
    p = pol([dict(when=dict(kind='main', call_index_lt=2), route_to='small')])
    d = sim(rows, p)
    back = (100 + 900 * 1.25 + 500) * 2.0 - (100 + 900 * 0.1 + 500) * 2.0  # call 2: reads become writes at big's price
    # call 0 moves with no cache reads, call 1 follows it on small (warm), call 2 returns to big (cold)
    assert d['unmoved_calls_on_a_cold_cache'] == 1 and d['switch_penalty_units'] == back == 2070.0
    assert sim(rows, p, switch_penalty=False)['switch_penalty_units'] == 0


def test_first_call_and_auxiliary_calls_moved_start_cold():
    d = sim([row(0, 's', 'big', read=900)], pol([dict(when=dict(kind='main'), route_to='small')]))
    assert d['switch_penalty_units'] == 900 * (1.25 - 0.1) * 0.5  # nothing on small has seen this session
    d = sim([row(0, 's', 'big', kind='auxiliary', aux='compression', read=900)], pol([dict(when=dict(kind='auxiliary'), route_to='small')]))
    assert d['switch_penalty_units'] == 900 * (1.25 - 0.1) * 0.5
    d = sim([row(0, 's', 'small', read=900)], pol([dict(when=dict(kind='main'), route_to='small')]))
    assert d['switch_penalty_units'] == 0  # already there: nothing moved


def test_unknown_usage_calls_are_still_routed_so_later_switch_state_is_not_hindsight():
    rows = [row(0, 's', 'big'), dict(row(1, 's', 'big'), output_tokens=None), row(2, 's', 'big', read=900)]
    p = pol([dict(when=dict(kind='main', call_index_gte=1), route_to='small')])
    d = sim(rows, p)
    assert d['calls_unknown_usage_left_out'] == 1 and d['calls_moved'] == 1
    assert d['switch_penalty_units'] == 0  # call 2 follows call 1 on small, even though call 1 was never priced
    unknown_size = dict(row(3, 's', 'big'), input_tokens=None, output_tokens=None)
    assert sim([unknown_size], pol([dict(when=dict(input_tokens_lt=10**9), route_to='small')]))['calls_moved'] == 0  # unknown size matches no size rule


def test_assumed_multiplier_calls_are_counted_and_warned(capsys):
    d = sim([row(0, 's', 'mystery'), row(1, 's', 'big')], pol([dict(when=dict(kind='main'), route_to='small')]))
    d['quality'] = rt.quality_evidence([], [], {}, MULT, d['targets'])
    assert d['actual_assumed_multiplier_calls'] == 1 and d['moved_calls_with_assumed_baseline'] == 1 and 'WARNING: 1 moved calls' in rt.render(d)


def test_missing_start_time_does_not_crash():
    d = sim([dict(row(0, 's', 'big'), started_at=None), row(1, 's', 'big')], pol([dict(when=dict(kind='main'), route_to='small')]), since=0)
    assert d['calls_priced'] == 2 and d['calls_moved'] == 2


def test_duplicate_keys_and_nan_in_a_policy_file_are_refused(tmp_path):
    f = tmp_path / 'p.json'
    f.write_text('{"rules": [{"when": {"kind": "main", "kind": "auxiliary"}, "route_to": "small"}]}', encoding='utf-8')
    with pytest.raises(rt.PolicyError, match='duplicate key'):
        rt.load_policy(f)
    f.write_text('{"rules": [{"when": {"input_tokens_lt": NaN}, "route_to": "small"}]}', encoding='utf-8')
    with pytest.raises(rt.PolicyError, match='NaN'):
        rt.load_policy(f)


def test_unknown_condition_key_is_rejected_by_the_allowlist_alone():
    with pytest.raises(rt.PolicyError, match='unknown condition'):
        pol([dict(when=dict(foo=1), route_to='small')])


def test_a_model_change_already_in_the_recording_is_not_charged():
    rows = [row(0, 's', 'big'), row(1, 's', 'small', read=900), row(2, 's', 'small', read=900)]
    d = sim(rows, pol([dict(when=dict(kind='auxiliary'), route_to='big')]))  # matches nothing in this traffic
    assert d['calls_moved'] == 0 and d['switch_penalty_units'] == 0 and d['unmoved_calls_on_a_cold_cache'] == 0
    assert d['simulated_units'][1] == d['actual_units'] and d['change_pct'][1] == 0.0


def test_recorded_switch_after_a_moved_call_is_not_charged():
    rows = [row(0, 's', 'big'), row(1, 's', 'small', read=900), row(2, 's', 'small', read=900)]
    d = sim(rows, pol([dict(when=dict(kind='main', call_index_lt=1), route_to='small')]))  # call 0 moves big -> small; the recording went to small anyway
    assert d['switch_penalty_units'] == 0 and d['unmoved_calls_on_a_cold_cache'] == 0
    rows = [row(0, 's', 'big'), row(1, 's', 'mid', read=900)]
    d = sim(rows, pol([dict(when=dict(kind='main', call_index_lt=1), route_to='small')]))
    assert d['unmoved_calls_on_a_cold_cache'] == 0  # call 1 reads mid's own cache, which moving call 0 did not touch
