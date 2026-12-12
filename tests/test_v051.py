"""v0.5.1: unknown is not zero in `whatif`, and digest days the ledger did not cover are unknown, not zero."""
import datetime
import json
from pathlib import Path

from test_budgets import DAY, call
from test_v05_review import unknown_call
from test_v2 import digest
from test_whatif import BASE, RES, mk, pol, run
from tokenscope import summary
from tokenscope import whatif as wi
from tokenscope.cli import main

# local noon today: digest windows are full local days, so calls at noon k days ago land on day -k whatever the DST
NOON = datetime.datetime.combine(datetime.date.today(), datetime.time(12)).timestamp()


def unknown(row):
    return dict(row, input_tokens=None, cached_input_tokens=None, cache_write_tokens=None)


def test_whatif_leaves_out_a_main_session_with_any_unknown_call_whole():
    other = [mk(i, 100 + 10 * i, 2000, 1000, 1000, sid='t') for i in range(3)]
    clean = run(BASE + other, RES)
    # session `t` gains a call without usage: its known calls are left out too (the replay needs every prompt size),
    # so the result is exactly the result for session `s` alone
    d = run(BASE + other + [unknown(mk(3, 140, 0, 0, 0, sid='t'))], RES)
    alone = run(BASE, RES)
    assert d['baseline'] == alone['baseline'] and d['policies'] == alone['policies']
    assert d['baseline']['total'] < clean['baseline']['total']
    assert d['left_out'] == dict(unknown_usage_rows=1, unknown_usage_sessions=1, known_rows_in_those_sessions=3,
                                 session_profiles=['p'])
    assert clean['left_out'] == dict(unknown_usage_rows=0, unknown_usage_sessions=0, known_rows_in_those_sessions=0,
                                     session_profiles=[])
    assert 'profiles p: partial' in wi.render(d)
    assert 'left out: 1 calls with unknown usage' in wi.render(d) and 'left out' not in wi.render(clean)


def test_whatif_profile_with_only_unknown_rows_is_unknown_not_zero():
    bad = [dict(unknown(mk(0, 0, 0, 0, 0, sid='b')), profile='bad')]
    d = run(BASE + bad, RES)
    assert d['baseline']['by_profile'] == {'bad': None, 'p': 15075} and d['baseline']['total'] == 15075
    assert all(p['by_profile']['bad'] is None for p in d['policies'])
    assert pol(d, 'clip results to 2K')['by_profile']['p'] == -9720
    out = wi.render(d)
    assert 'total 15,075; bad unknown, p 15,075' in out
    clip = next(line for line in out.splitlines() if line.startswith('clip results to 2K'))
    assert 'bad unknown' in clip and 'p -64.5%' in clip
    only = run(bad)
    assert only['baseline']['total'] is None and all(p['total'] is None for p in only['policies'])
    assert 'total unknown' in wi.render(only) and '(unknown of total' in wi.render(only)


def test_whatif_non_main_unknown_row_is_counted_but_keeps_the_session():
    aux = dict(unknown(mk(5, 15, 0, 0, 0)), kind='auxiliary')
    no_sid = unknown(mk(6, 16, 0, 0, 0, sid=None))  # a main call without a session id is not part of any replay
    d = run(BASE + [aux, no_sid], RES)
    assert d['baseline'] == run(BASE, RES)['baseline']
    assert d['left_out'] == dict(unknown_usage_rows=2, unknown_usage_sessions=0, known_rows_in_those_sessions=0,
                                 session_profiles=[])


def test_digest_days_before_the_ledger_are_unknown_not_zero(tmp_path):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    call(db, 1, NOON - 2 * DAY)  # the ledger starts two days ago; yesterday has no call but is covered
    m = summary.digest_metrics(home, None, 4, NOON)
    assert m['uncovered_days'] == 2 and m['daily_min'] == 0 and m['daily_max'] == m['weighted'] > 0
    call(db, 2, NOON - 5 * DAY)  # now the ledger covers the whole window: the empty days are a real 0
    full = summary.digest_metrics(home, None, 4, NOON)
    assert full['uncovered_days'] == 0 and full['daily_min'] == 0 and full['weighted'] == m['weighted']


def test_digest_without_a_ledger_is_unknown_not_zero(tmp_path):
    m = summary.digest_metrics(tmp_path / 'nowhere', None, 3, NOON)
    assert m['weighted'] is None and m['uncovered_days'] == 3 and m['daily_min'] is None and m['calls'] == 0


def test_diff_uses_covered_days_and_gives_no_change_with_uncovered_days(tmp_path):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    call(db, 1, NOON - DAY)  # one covered day of the four: 1,050 weighted units
    base = summary.digest_metrics(home, None, 4, NOON)
    d = summary.diff_metrics(base, base)
    assert d['uncovered_days'] == [3, 3] and d['baseline_per_day'] == d['current_per_day'] == base['weighted']
    assert d['change_pct'] is None  # not /4 days, and no change figure while a side has uncovered days
    old = {k: v for k, v in base.items() if k != 'uncovered_days'}  # pinned before v0.5.1: treated as fully covered
    old_cover = dict(old, days=1)
    assert summary.diff_metrics(old_cover, old_cover)['change_pct'] == 0
    nothing = summary.digest_metrics(tmp_path / 'nowhere', None, 2, NOON)
    assert summary.diff_metrics(nothing, nothing)['baseline_per_day'] is None


def test_whatif_cli_with_unknown_usage(tmp_path, capsys):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    call(db, 1, NOON - 600)
    unknown_call(db, 2, NOON - 500, sid='u')
    assert main(['whatif', '--home', str(home), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['left_out']['unknown_usage_rows'] == 1 and d['baseline']['total'] > 0
    assert main(['whatif', '--home', str(home)]) == 0
    assert 'left out: 1 calls with unknown usage' in capsys.readouterr().out
    assert main(['whatif', '--home', str(home), '--profile', 'nobody']) == 0  # nothing at all: no crash
    assert 'total unknown' in capsys.readouterr().out


def test_digest_script_without_a_ledger_says_unknown(tmp_path):
    home, out = tmp_path / 'nowhere', tmp_path / 'reports'
    assert digest('--home', str(home), '--out', str(out), '--pin').returncode == 0
    pinned = json.loads((out / 'baseline.json').read_text(encoding='utf-8'))
    assert pinned['weighted'] is None and pinned['uncovered_days'] == 7
    r = digest('--home', str(home), '--out', str(out))
    assert r.returncode == 0, r.stderr
    text = Path(r.stdout.strip()).read_text(encoding='utf-8')
    assert '"uncovered_days": [' in text and '"change_pct": null' in text and '"baseline_per_day": null' in text
