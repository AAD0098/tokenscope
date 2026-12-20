"""anomalies: labelled deterministic fixtures. Expected findings and abstentions were written down before the code
change; each case is {day offset k (days before now): input tokens}, scored on yesterday (k=1) with weighted_units.
HIGH = a flagged high metric on that day; state is the weighted_units state."""
import pytest

from test_anomalies import add, rep
from tokenscope import anomalies

CYCLE = {k: 10_000 + 100 * (k % 3) for k in range(20, 0, -1)}
VARIABLE = [3000, 28000, 6000, 22000, 2500, 30000, 9000, 18000, 4000, 26000]


def days(**over):
    d = dict(CYCLE)
    d.update({int(k[1:]): v for k, v in over.items()})
    return d


def wk(k):
    """Weekday (0 = Monday) of the day k days before now, with yesterday (k=1) pinned to a Tuesday: the fixture is a
    weekday/weekend pattern whose scored day must be a weekday, whatever day the suite runs on."""
    return (2 - k) % 7


# name: (days, kwargs for add-unknown days, expected: None = abstain, else weighted_units state)
CASES = {
    'zero_baseline_small': ({20: 1, 1: 2000}, None),
    'zero_baseline_large': ({20: 1, 1: 200_000}, 'new_activity'),
    'near_zero_small': ({**{k: 100 for k in range(20, 1, -1)}, 1: 3000}, None),
    'near_zero_large': ({**{k: 100 for k in range(20, 1, -1)}, 1: 100_000}, 'new_activity'),
    'sparse_weekly': ({k: 10_000 for k in range(20, 0, -1) if k % 7 == 1}, None),
    'genuine_spike': (days(d1=80_000), 'unexpected_deviation'),
    'repeated_spike': (days(d1=80_000, d2=80_000), 'repeated_deviation'),
    'variable_legit': ({k: VARIABLE[k % 10] for k in range(20, 0, -1)} | {1: 28_000}, None),
    'short_window': ({4: 10_000, 3: 10_100, 2: 10_000, 1: 90_000}, None),
    'small_rise_real_baseline': (days(d1=10_500), None),
    'weekday_weekend_normal': ({k: 0 if wk(k) >= 5 else 10_000 for k in range(20, 0, -1)}, None),
    'weekday_weekend_spike': ({k: 0 if wk(k) >= 5 else 10_000 for k in range(20, 0, -1)} | {1: 90_000}, 'unexpected_deviation'),
}
UNKNOWN = {'missing_unknown_day_not_scored': ({**CYCLE, 1: None}, None),
           'missing_baseline_gaps_still_flag': ({k: v for k, v in CYCLE.items() if k % 4} | {1: 80_000}, 'unexpected_deviation')}


def run(tmp_path, spec):
    db = tmp_path / 'hermes' / 'tokenscope' / 'ledger.sqlite3'
    for k, v in sorted(spec.items(), reverse=True):
        if v is None:
            add(db, k, 0, usage={'input_tokens': 5000})  # usage unknown
        else:
            add(db, k, v)
    return rep(tmp_path / 'hermes')


def verdict(d):
    last = d['days'][-1]['metrics']
    m = last.get('weighted_units')
    high = any(x['flagged'] and x['direction'] == 'high' for x in last.values())
    return high, m


@pytest.mark.parametrize('name', [*CASES, *UNKNOWN])
def test_labelled_case(tmp_path, name):
    spec, want = {**CASES, **UNKNOWN}[name]
    high, m = verdict(run(tmp_path, spec))
    assert high == (want is not None), (name, m)
    if want:
        assert m['state'] == want
    elif m is not None:
        assert m.get('state', 'insufficient_baseline') in ('insufficient_baseline', 'expected_variability'), m


def test_confusion_matrix(tmp_path_factory, capsys):
    tp = fp = tn = fn = 0
    for name, (spec, want) in {**CASES, **UNKNOWN}.items():
        high, _ = verdict(run(tmp_path_factory.mktemp(name), spec))
        tp += high and want is not None
        fn += (not high) and want is not None
        fp += high and want is None
        tn += (not high) and want is None
    with capsys.disabled():
        print(f'\nCONFUSION tp={tp} fn={fn} fp={fp} tn={tn}')
    assert fp == 0 and fn == 0


def test_new_activity_is_labelled_not_scored(tmp_path):
    d = run(tmp_path, {20: 1, 1: 200_000})
    m = d['days'][-1]['metrics']['weighted_units']
    assert m['score'] is None and m['flagged'] and m['state'] == 'new_activity'
    assert d['alerts'][0]['state'] == 'new_activity' and 'new activity' in anomalies.render(d)
