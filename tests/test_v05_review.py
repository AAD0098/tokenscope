"""Regression tests from the v0.5 review: unknown is not zero in budgets/windows/digests, exact percentile ranks,
report/anomalies window consistency, and the error paths of `report --out`."""
import json
import time

from test_anomalies import home_of, rep
from test_budgets import DAY, call as bcall, make_home, run as brun, suggest_json, rule
from tokenscope import dashboard_data, summary
from tokenscope.budgets import percentile
from tokenscope.cli import main
from tokenscope.core import record

NOW = time.time()


def unknown_call(db, n, start, sid='s', provider='p', **extra):
    # usage reports only input/output: the cache fields (and so the weighted total) are unknown
    assert record(db, 'post_api_request', {'api_request_id': f'u{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': start + 1, 'usage': {'input_tokens': 5000, 'output_tokens': 7},
                                           'provider': provider, **extra})


def test_percentile_rank_is_exact():
    assert percentile(list(range(1, 11)), 70) == 7
    assert percentile(list(range(1, 101)), 7) == 7  # ceil(7 / 100 * 100) in floats is 8 (7.000000000000001)
    assert percentile(list(range(1, 51)), 14) == 7  # likewise 14 / 100 * 50
    assert percentile(list(range(1, 11)), 99.5) == 10 and percentile(list(range(1, 11)), 0.1) == 1


def test_budgets_period_with_any_unknown_row_is_excluded(tmp_path, capsys):
    home = make_home(tmp_path, [2] * 10, write=0)
    unknown_call(home / 'tokenscope' / 'ledger.sqlite3', 999, NOW - 3 * DAY - 700)  # same day as two known calls
    _, d = suggest_json(capsys, home)
    r = rule(d, 'max_weighted_day')
    assert r['excluded_unknown'] == 1 and r['periods_used'] == 8  # not 9: the partial sum is not a value


def test_budgets_empty_covered_period_is_zero_not_unknown(tmp_path, capsys):
    home = make_home(tmp_path, [0] * 10 + [1])  # one row, 10 days ago: nothing in the last 7 days
    _, d = suggest_json(capsys, home, '--days', '7')
    r = rule(d, 'max_weighted_day')
    assert r['excluded_unknown'] == 0 and r['periods_used'] == 7 and 'p95 is 0' in r['reason']


def test_budgets_show_empty_and_missing(tmp_path, capsys):
    home = make_home(tmp_path, [1])
    _, out, _ = brun(capsys, 'show', '--home', str(home), '--json')
    assert json.loads(out)['valid'] is None
    (home / 'tokenscope' / 'budgets.json').write_text('{}')
    code, out, _ = brun(capsys, 'show', '--home', str(home), '--json')
    assert code == 3 and json.loads(out)['valid'] is False
    assert main(['check', '--home', str(home)]) == 3  # what `check` does with the same file


def test_budgets_and_check_apply_the_same_multipliers(tmp_path, capsys):
    home = make_home(tmp_path, [], write=0)
    for k in range(10):
        for i in range(2):  # two calls of model opus-x per day
            assert record(home / 'tokenscope' / 'ledger.sqlite3', 'post_api_request', {
                'api_request_id': f'm{k}-{i}', 'session_id': 's', 'started_at': NOW - k * DAY - 600 - i, 'model': 'opus-x',
                'ended_at': NOW - k * DAY - 599 - i, 'provider': 'p',
                'usage': {'input_tokens': 1000, 'cache_read_tokens': 0, 'cache_write_tokens': 0, 'output_tokens': 10,
                          'prompt_tokens': 1000}})
    _, plain = suggest_json(capsys, home)
    (home / 'tokenscope' / 'limits.json').write_text(json.dumps({'multipliers': {'opus': 3}}))
    _, scaled = suggest_json(capsys, home)
    assert rule(scaled, 'max_weighted_day')['limit'] > 2 * rule(plain, 'max_weighted_day')['limit']  # config is applied
    assert main(['budgets', 'suggest', '--home', str(home), '--write']) == 0
    capsys.readouterr()
    assert main(['check', '--home', str(home)]) == 0  # check weighs with the same multipliers, so its own limits hold
    # and it really applies them: limits sized from the unscaled history are breached (a check that ignored the
    # multipliers would pass both assertions above)
    (home / 'tokenscope' / 'budgets.json').write_text(json.dumps(
        {'max_weighted_day': rule(plain, 'max_weighted_day')['limit']}))
    assert main(['check', '--home', str(home)]) == 1


def test_windows_all_unknown_is_unknown_and_mixed_is_a_lower_bound(tmp_path, capsys):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    unknown_call(db, 1, NOW - 600)
    unknown_call(db, 2, NOW - 500)
    assert main(['windows', '--home', str(home), '--limit-5h', '1000', '--json']) == 0
    w = json.loads(capsys.readouterr().out)['routes']['p']['5h']
    assert w['used'] is None and w['unknown_usage_calls'] == 2 and w['lower_bound'] is False
    assert w['pct_of_limit'] == w['pct_of_peak'] == w['background_budget_pct'] == 'unknown'
    assert w['peak_in_data'] is None  # no known call in the loaded data: the peak is unknown, not 0
    assert main(['windows', '--home', str(home), '--limit-5h', '1000']) == 0
    out = capsys.readouterr().out
    assert 'used unknown' in out and 'peak unknown' in out and 'peak 0' not in out
    bcall(db, 3, NOW - 400)  # one known call joins the window
    assert main(['windows', '--home', str(home), '--limit-5h', '1000', '--json']) == 0
    w = json.loads(capsys.readouterr().out)['routes']['p']['5h']
    assert w['used'] > 0 and w['lower_bound'] is True and w['pct_of_limit'] != 'unknown'
    assert w['peak_in_data'] > 0
    assert main(['windows', '--home', str(home), '--limit-5h', '1000']) == 0
    out = capsys.readouterr().out
    assert 'used at least' in out and 'pct at least' in out  # the percentage is a lower bound too


def test_digest_all_unknown_day_profile_and_period_are_none_not_zero(tmp_path):
    home = tmp_path / 'hermes'
    bdb, udb = home / 'tokenscope' / 'ledger.sqlite3', home / 'profiles' / 'bad' / 'tokenscope' / 'ledger.sqlite3'
    bcall(bdb, 1, NOW - DAY)  # yesterday: known
    unknown_call(bdb, 2, NOW - 2 * DAY)  # two days ago: only unknown
    unknown_call(udb, 3, NOW - DAY)  # profile `bad`: only unknown
    m = summary.digest_metrics(home, None, 2, NOW)
    assert m['profiles']['bad']['weighted'] is None and m['profiles']['default']['weighted'] is not None
    # two days: the all-unknown one is left out of min/max instead of being a 0 low
    assert m['daily_min'] == m['daily_max'] == m['weighted'] > 0
    only_unknown = summary.digest_metrics(home, ['bad'], 2, NOW)
    assert only_unknown['weighted'] is None and only_unknown['profiles']['bad']['unknown_usage_calls'] == 1
    # `bad`'s ledger starts yesterday: the day before is not covered (unknown, not 0) and the unknown day is out
    assert only_unknown['daily_max'] is None and only_unknown['daily_min'] is None and only_unknown['uncovered_days'] == 1
    base = summary.digest_metrics(home, None, 2, NOW)
    d = summary.diff_metrics(base, base)
    assert d['unknown_usage_profiles'] == ['bad'] and d['common_profiles'] == 1


def test_summary_with_only_unknown_calls_says_unknown_not_zero(tmp_path):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    unknown_call(db, 1, NOW - 300)
    unknown_call(db, 2, NOW - 90_000)  # previous period: only unknown too
    d = summary.build(home, days=1, now=NOW)
    assert d['calls'] == 1 and d['weighted'] is None and d['prev_weighted'] is None and d['change_pct'] is None
    text = summary.render(d, 'today')
    assert 'unknown weighted units' in text and 'window:  p: 5h unknown' in text
    assert dashboard_data.overview(home, None, 1, NOW)['today']['weighted'] is None


def test_anomalies_baseline_leaves_out_the_partial_ledger_start_day(tmp_path):
    d = rep(home_of(tmp_path, oldest=20))
    # yesterday's baseline: the 19 earlier covered days (20..2 days ago) minus the ledger's first, partial day
    assert d['days'][-1]['metrics']['weighted_units']['baseline_days'] == 18


def test_anomalies_no_covered_days_header(tmp_path, capsys):
    assert main(['anomalies', '--home', str(tmp_path / 'none')]) == 0
    out = capsys.readouterr().out
    assert 'no covered days' in out and 'None' not in out


def test_anomalies_local_with_data(tmp_path, capsys):
    home = home_of(tmp_path, spike=300_000)
    assert main(['anomalies', '--home', str(home), '--local', '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['window']['timezone'] == 'local' and d['summary']['days_flagged'] >= 1
    assert main(['anomalies', '--home', str(home), '--local']) == 0 and 'high' in capsys.readouterr().out


def test_anomalies_partial_ledger_start_day_is_not_scored(tmp_path, capsys):
    d = rep(home_of(tmp_path, oldest=5))
    start = d['excluded']['partial_start_day']
    assert start and start not in [x['day'] for x in d['days']]


def test_has_rules_is_shared_by_check_and_show():
    from tokenscope import gate
    assert not gate.has_rules({}) and not gate.has_rules({'routes': {}})
    assert gate.has_rules({'max_weighted_day': 1}) and gate.has_rules({'routes': {'p': {'max_weighted_5h': 1}}})
