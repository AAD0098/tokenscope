"""anomalies: robust median/MAD flags on synthetic homes (one ledger row per fake day unless stated)."""
import datetime
import importlib.util
import json
import sys
import time
import types

import pytest

from test_dashboard_support import DASHBOARD
from tokenscope import anomalies, sources
from tokenscope.cli import main
from tokenscope.core import record

NOW = time.time()
DAY = 86400
N = [0]


def add(db, k, inp, sid=None, out=10, usage=None):
    """One call `k` days before NOW (so on the UTC day `k` days before today)."""
    N[0] += 1
    t = NOW - k * DAY
    usage = usage or {'input_tokens': inp, 'output_tokens': out, 'cache_read_tokens': 0, 'cache_write_tokens': 0,
                      'prompt_tokens': inp}
    assert record(db, 'post_api_request', {'api_request_id': f'a{N[0]}', 'session_id': sid or f's{k}-{N[0]}',
                                           'started_at': t, 'ended_at': t + 1, 'usage': usage, 'provider': 'p'})


def home_of(tmp_path, oldest=20, spike=None, dip=None, unknown=None, extra=None):
    """Days `oldest`..1 with a 10000/10100/10200 input cycle; optional spike/dip/unknown-usage day, extra calls."""
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    for k in range(oldest, 0, -1):
        if k == unknown:
            add(db, k, 0, usage={'input_tokens': 5000})  # no output tokens: usage unknown
        else:
            add(db, k, spike if k == 1 and spike else dip if k == 3 and dip else 10_000 + 100 * (k % 3))
    for k, inp in extra or ():
        add(db, k, inp)
    return home


def rep(home, **kw):
    return anomalies.report(sources.load_requests(home, None, NOW - 60 * DAY), sources.load_sessions(home), NOW,
                            covered_from=sources.ledger_start(home), **kw)


def day(d, name):
    return d['days'][-1]['metrics'][name]  # the last scored day is yesterday


def test_modified_z_hand_computed():
    # base 10,12,14,16,18,20,22: median 16, |dev| 6,4,2,0,2,4,6 -> MAD 4; x=40: 0.6745 * 24 / 4
    med, s = anomalies.score(40, [10, 12, 14, 16, 18, 20, 22])
    assert med == 16 and s == pytest.approx(0.6745 * 6)
    # MAD 0 (six 5s and a 9): mean abs dev about the median 4/7; x=8: 3 / (1.2533 * 4/7)
    assert anomalies.score(8, [5, 5, 5, 5, 5, 5, 9])[1] == pytest.approx(3 / (1.2533 * 4 / 7))
    assert anomalies.score(8, [5] * 7) == (5, None)  # flat


def test_spike_flagged_high_dip_low(tmp_path):
    d = rep(home_of(tmp_path, spike=300_000, dip=100))
    m = day(d, 'weighted_units')
    assert m['flagged'] and m['direction'] == 'high' and m['score'] > 3.5 and m['baseline_days'] >= 7
    low = next(x for x in d['days'] if x['metrics']['weighted_units']['direction'] == 'low' and x['metrics']['weighted_units']['flagged'])
    assert low['day'] == (datetime.datetime.fromtimestamp(NOW - 3 * DAY, datetime.timezone.utc)).date().isoformat()
    assert d['method'] == anomalies.METHOD and d['summary']['days_flagged'] == 2
    assert 'unusual compared with your recent baseline' in anomalies.render(d)
    assert 'waste' not in anomalies.render(d).lower() and '$' not in anomalies.render(d)


def test_quiet_home_has_no_flags_and_flat_calls_have_no_score(tmp_path):
    d = rep(home_of(tmp_path))
    assert d['summary']['days_flagged'] == 0 and d['sessions'] == []
    c = day(d, 'calls')  # one call every day: MAD and mean deviation are both 0
    assert c['score'] is None and c['reason'] == 'flat baseline' and not c['flagged']


def test_mad_zero_falls_back_to_mean_deviation(tmp_path):
    home = home_of(tmp_path, oldest=12, extra=[(5, 10_000)] * 1 + [(1, 10_000)] * 7)  # day 5: 2 calls; day 1: 8 calls
    c = day(rep(home, days=1), 'calls')
    assert c['value'] == 8 and c['baseline_median'] == 1 and c['flagged'] and c['direction'] == 'high'
    assert c['score'] == pytest.approx(7 / (1.2533 / 10), abs=0.01)  # 10 values: the ledger's partial first day is not baseline


def test_not_enough_history(tmp_path):
    d = rep(home_of(tmp_path, oldest=5, spike=300_000))
    m = day(d, 'weighted_units')
    assert m['score'] is None and m['reason'] == 'not enough history' and not m['flagged']
    assert d['summary']['metrics_scored'] == 0 and d['summary']['metrics_not_scored']['not enough history'] > 0
    assert rep(home_of(tmp_path / 'b', oldest=5, spike=300_000), min_baseline=3)['summary']['days_flagged'] == 1


def test_unknown_usage_day_is_excluded_and_listed(tmp_path):
    d = rep(home_of(tmp_path, unknown=4))
    entry = next(x for x in d['days'] if x['day'] in d['excluded']['unknown_usage']['days'])
    assert entry['metrics']['weighted_units'] == dict(value=None, score=None, flagged=False, reason='unknown usage')
    assert len(d['excluded']['unknown_usage']['days']) == 1 and entry['metrics']['calls']['value'] == 1
    assert day(d, 'weighted_units')['baseline_days'] == day(d, 'calls')['baseline_days'] - 1  # not in the baseline
    assert 'left out of weighted scores' in anomalies.render(d)


def test_uncovered_days_are_ignored(tmp_path):
    d = rep(home_of(tmp_path, oldest=10), days=28)
    assert len(d['excluded']['uncovered']) == 18  # 28 window days minus the 10 covered ones (day 0 is today, unscored)
    assert not {x['day'] for x in d['days']} & set(d['excluded']['uncovered'])
    assert max(d['excluded']['uncovered']) < min(x['day'] for x in d['days'])
    assert day(d, 'calls')['baseline_days'] <= 9  # uncovered days never pad the baseline


def test_session_outlier_flagged(tmp_path):
    d = rep(home_of(tmp_path, extra=[(2, 900_000)]))
    assert len(d['sessions']) == 1
    s = d['sessions'][0]
    assert s['metrics']['weighted_units']['flagged'] and len(s['session']) == 8 and 's2-' not in json.dumps(d)
    assert d['summary']['sessions_flagged'] == 1


def test_rebuild_storm_is_a_rate_not_a_long_session(tmp_path):
    home = home_of(tmp_path)
    db = home / 'tokenscope' / 'ledger.sqlite3'
    rebuild = {'input_tokens': 10_000, 'output_tokens': 10, 'cache_read_tokens': 0, 'cache_write_tokens': 40_000,
               'prompt_tokens': 50_000}  # prompt = uncached + read + write, or the observer rejects the usage
    for i in range(20):  # baseline: 20 sessions of 12 calls, no rebuilds
        for _ in range(12):
            add(db, 1 + i % 20, 10_000, sid=f'base{i}')
    for j in range(200):  # long session: 6 rebuilds in 200 calls (3%)
        add(db, 2, 10_000, sid='long', usage=rebuild if j < 6 else None)
    for j in range(12):  # short storm: 4 rebuilds in 12 calls (33%)
        add(db, 2, 10_000, sid='storm', usage=rebuild if j < 4 else None)
    d = rep(home)
    flagged = {s['session']: s['metrics'] for s in d['sessions'] if 'cache_rebuild_rate' in s['metrics']}
    assert len(flagged) == 1
    (m,) = (x['cache_rebuild_rate'] for x in flagged.values())
    assert m['cache_rebuilds'] == 4 and m['value'] == pytest.approx(4 / 12, abs=1e-4) and m['direction'] == 'high'
    # every session in the window is a baseline value only with at least RATE_MIN_CALLS calls
    assert m['baseline_days'] == 22


def test_session_scores_use_a_log_scale(tmp_path):
    # heavy tail: 60 sessions spread log-uniformly over 2k..200k input. On the raw scale about a quarter of them would
    # score past 3.5; on the log scale only the 2,000x session does, and 4x the median does not.
    spread = [(1 + i % 20, round(2_000 * 10 ** (i / 59 * 2))) for i in range(60)]
    home = home_of(tmp_path, extra=spread + [(2, 45_000), (1, 20_000_000)])
    flagged = [s['metrics']['weighted_units']['value'] for s in rep(home)['sessions'] if 'weighted_units' in s['metrics']]
    assert len(flagged) == 1 and flagged[0] > 19_000_000
    assert anomalies.METHOD.endswith('sessions on a log1p scale')


def test_cli_json_shape_and_fail_on_anomaly(tmp_path, capsys):
    spiky, quiet, dip = (home_of(tmp_path / n, spike=sp, dip=dp) for n, sp, dp in
                         (('a', 300_000, None), ('b', None, None), ('c', None, 100)))
    assert main(['anomalies', '--home', str(spiky), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert set(d) >= {'window', 'threshold', 'method', 'days', 'sessions', 'excluded', 'notes'} and d['threshold'] == 3.5
    assert set(d['excluded']) == {'uncovered', 'partial_start_day', 'unknown_usage'} and d['window']['days'] == 28
    assert main(['anomalies', '--home', str(spiky)]) == 0 and 'high' in capsys.readouterr().out
    assert main(['anomalies', '--home', str(spiky), '--fail-on-anomaly']) == 1
    assert main(['anomalies', '--home', str(quiet), '--fail-on-anomaly']) == 0
    assert main(['anomalies', '--home', str(dip), '--fail-on-anomaly']) == 0  # a low anomaly never fails
    assert main(['anomalies', '--home', str(spiky), '--threshold', '10000', '--fail-on-anomaly']) == 0
    capsys.readouterr()
    assert main(['anomalies', '--home', str(tmp_path / 'none'), '--local']) == 0  # no ledger: reported, not an error


@pytest.fixture
def api(tmp_path, monkeypatch):
    home = home_of(tmp_path, spike=300_000)
    hc = types.ModuleType('hermes_constants')
    hc.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, 'hermes_constants', hc)
    spec = importlib.util.spec_from_file_location('ts_plugin_api_anomalies', DASHBOARD / 'plugin_api.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dashboard_route(api):
    r = api.get_anomalies()
    assert r['status'] == 'ok' and r['scope']['mode'] == 'profile' and r['scope']['profile'] == 'default' and r['summary']['days_flagged'] == 1
    assert api.get_anomalies(days=3)['window']['days'] == 3 and api.get_anomalies(profile='nope')['status'] == 'error'


def test_dashboard_anomalies_days_are_clamped(api):
    assert api.get_anomalies(days=0)['window']['days'] == 1
    assert api.get_anomalies(days=-5)['window']['days'] == 1
    assert api.get_anomalies(days=1000)['window']['days'] == 90  # the route clamps to 1..90
