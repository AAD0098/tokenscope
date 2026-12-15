"""anomalies phase 1: seasonal baseline, per-project scoring/thresholds, quality-aware view, alerts."""
import datetime
import json
import sqlite3

import pytest

from test_anomalies import DAY, NOW, add
from tokenscope import anomalies, outcomes, sources
from tokenscope.cli import main


def weekday(k):
    return (datetime.datetime.fromtimestamp(NOW - k * DAY, datetime.timezone.utc)).weekday()


def iso(k):
    return datetime.datetime.fromtimestamp(NOW - k * DAY, datetime.timezone.utc).date().isoformat()


def weekend_home(tmp_path, oldest=70):
    """Weekdays ~10000 input, Saturdays and Sundays ~1000; the latest Saturday carries 5000 (k0)."""
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    k0 = next(k for k in range(1, 8) if weekday(k) == 5)
    for k in range(oldest, 0, -1):
        base = 1000 if weekday(k) >= 5 else 10_000
        add(db, k, 5000 if k == k0 else base + 10 * (k % 3))
    return home, k0


def rep(home, **kw):
    return anomalies.report(sources.load_requests(home, None, NOW - 90 * DAY), sources.load_sessions(home), NOW,
                            covered_from=sources.ledger_start(home), **kw)


def entry(d, k):
    return next(x for x in d['days'] if x['day'] == iso(k))['metrics']['weighted_units']


def test_seasonal_flags_what_rolling_misses(tmp_path):
    home, k0 = weekend_home(tmp_path)
    roll, seas = rep(home, days=k0), rep(home, days=k0, seasonal=True)
    assert entry(roll, k0)['direction'] != 'high'  # 5000 is below the mixed weekday median: no high flag
    m = entry(seas, k0)
    assert m['flagged'] and m['direction'] == 'high' and m['baseline_days'] == 8 and m['baseline_median'] < 2000
    assert seas['window']['baseline'] == 'seasonal' and roll['window']['baseline'] == 'rolling'
    assert 'same weekday' in seas['method'] and seas['method'] != roll['method'] and seas['min_baseline'] == 4
    assert roll['min_baseline'] == 7 and seas['sessions'] == roll['sessions']
    assert 'same weekday' in anomalies.render(seas)


def test_seasonal_needs_history(tmp_path):
    home, k0 = weekend_home(tmp_path, oldest=20)  # only 2-3 matching weekdays, fewer than 4
    m = entry(rep(home, days=k0, seasonal=True), k0)
    assert m['reason'] == 'not enough history' and m['score'] is None and not m['flagged']
    assert m['baseline_days'] < 4


def test_unknown_usage_day_is_not_baseline_and_not_zero_in_seasonal(tmp_path):
    home, k0 = weekend_home(tmp_path)
    db = home / 'tokenscope' / 'ledger.sqlite3'
    add(db, k0 + 7, 0, usage={'input_tokens': 5000})  # a same-weekday baseline day gains a call with no usage
    d = rep(home, days=k0, seasonal=True)
    assert entry(d, k0)['baseline_days'] == 7  # that day has no weighted value: left out, not 0
    unk = rep(home, days=k0 + 7)['days']
    assert next(x for x in unk if x['day'] == iso(k0 + 7))['metrics']['weighted_units']['reason'] == 'unknown usage'


def project_home(tmp_path, spikes=('alpha', 'beta'), unknown=None):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    sids = []
    for p in ('alpha', 'beta'):
        for k in range(20, 0, -1):
            sids.append((f'{p}{k}', p))
            if (p, k) == unknown:
                add(db, k, 0, sid=f'{p}{k}', usage={'input_tokens': 5000})
            else:
                add(db, k, 300_000 if k == 1 and p in spikes else 10_000 + 100 * (k % 3), sid=f'{p}{k}')
    add(db, 2, 10_000, sid='ghost')
    add(db, 2, 10_000, sid='ghost')
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('CREATE TABLE sessions (id, model, cwd, git_repo_root, parent_session_id)')
        c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', [(s, None, None, f'C:/work/{p}', None) for s, p in sids])
    return home


def test_by_project_scores_each_against_own_baseline_with_overrides(tmp_path):
    home = project_home(tmp_path)
    d = rep(home, by_project=True, include_projects=True,
            project_cfg={'projects': {'beta': {'threshold': 1e9}}})
    by = {p['project']: p for p in d['projects']}
    assert set(by) == {'alpha', 'beta'} and by['beta']['threshold'] == 1e9 and by['alpha']['threshold'] == 3.5
    assert [x['day'] for x in by['alpha']['days']] == [iso(1)] and by['beta']['days'] == []
    assert d['unmatched'] == {'rows': 2, 'sessions': 1}  # counted, never scored as a project
    assert [a['key'] for a in d['alerts'] if a['scope'] == 'project'] == [f'alpha@{iso(1)}']
    assert anomalies.has_high(d)
    hashed = rep(home, by_project=True)
    assert {p['project'] for p in hashed['projects']} == {sources.sid8('alpha'), sources.sid8('beta')}
    assert 'alpha' not in json.dumps(hashed['projects']) and 'alpha' not in anomalies.render(hashed)
    assert 'unmatched (not scored): 2 calls in 1 sessions' in anomalies.render(hashed)


def test_by_project_unknown_usage_day_is_listed_not_scored(tmp_path):
    d = rep(project_home(tmp_path, spikes=(), unknown=('alpha', 5)), by_project=True)
    alpha = next(p for p in d['projects'] if p['project'] == sources.sid8('alpha'))
    assert alpha['unknown_usage_days'] == [iso(5)] and alpha['days'] == []
    assert alpha['days_scored'] == next(p for p in d['projects'] if p['project'] == sources.sid8('beta'))['days_scored'] - 1


def test_alerts_list_high_only_in_stable_order(tmp_path):
    home = project_home(tmp_path, spikes=('alpha',))
    d = rep(home, by_project=True, include_projects=True)
    keys = [(a['scope'], a['key']) for a in d['alerts']]
    assert keys[0][0] == 'day' and keys[-1] == ('project', f'alpha@{iso(1)}') and keys == sorted(
        keys, key=lambda k: ['day', 'session', 'project'].index(k[0]))
    a = d['alerts'][-1]
    assert set(a) == {'scope', 'key', 'metric', 'value', 'baseline_median', 'score', 'state'} and a['metric'] == 'weighted_units'
    assert a['score'] > 3.5 and a['value'] > a['baseline_median']
    assert not [a for a in rep(project_home(tmp_path / 'q', spikes=()), by_project=True)['alerts'] if a['scope'] == 'project']


@pytest.mark.parametrize('text', [
    '{', '[]', '{"bogus": 1}', '{"threshold": -1}', '{"threshold": 0}', '{"threshold": "3"}', '{"threshold": true}',
    '{"threshold": NaN}', '{"threshold": Infinity}', '{"min_baseline": 2.5}', '{"min_baseline": 0}',
    '{"projects": []}', '{"projects": {"a": 3}}', '{"projects": {"a": {"x": 1}}}', '{"projects": {"a": {"threshold": -2}}}'])
def test_config_validation_exits_3(tmp_path, capsys, text):
    home = project_home(tmp_path)
    (home / 'tokenscope' / 'anomalies.json').write_text(text, encoding='utf-8')
    assert main(['anomalies', '--home', str(home)]) == 3
    err = capsys.readouterr().err
    assert 'config error' in err and str(home / 'tokenscope' / 'anomalies.json') in err


def test_cli_config_flags_win_and_fail_on_project_flag(tmp_path, capsys):
    home = project_home(tmp_path, spikes=('alpha',))
    cfg = home / 'tokenscope' / 'anomalies.json'
    cfg.write_text('{"threshold": 1000000, "projects": {"alpha": {"threshold": 3.5}}}', encoding='utf-8')
    base = ['anomalies', '--home', str(home), '--fail-on-anomaly']
    assert main(base) == 0  # file threshold hides the day flag; projects not requested
    assert main([*base, '--by-project']) == 1  # the per-project override flags alpha
    assert main([*base, '--by-project', '--threshold', '1000000']) == 1  # per-project entry beats the flag
    cfg.write_text('{}', encoding='utf-8')
    assert main([*base, '--threshold', '1000000']) == 0
    capsys.readouterr()
    assert main(['anomalies', '--home', str(home), '--by-project', '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['alerts'] and d['unmatched']['rows'] == 2
    assert sources.sid8('alpha') in json.dumps(d) and 'work/alpha' not in json.dumps(d)


def quality_home(tmp_path, day1_tasks, base_pass, day1_pass, spike=True):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    tasks = []
    for k in range(20, 0, -1):
        add(db, k, 300_000 if k == 1 and spike else 10_000 + 100 * (k % 3), sid=f'd{k}')
        if k > 1:
            tasks.append((f'b{k}', base_pass, f'd{k}'))
    tasks += [(f'y{i}', day1_pass(i), 'd1') for i in range(day1_tasks)]
    f = tmp_path / 'r.jsonl'
    f.write_text('\n'.join(json.dumps(dict(id=i, passed=bool(p), session_id=s)) for i, p, s in tasks), encoding='utf-8')
    return home, f


@pytest.mark.parametrize('n, base, day1, verdict', [
    (0, True, lambda i: True, 'no quality data'),
    (3, True, lambda i: False, 'too few tasks'),
    (10, True, lambda i: False, 'pass rate lower than baseline'),
    (10, False, lambda i: True, 'pass rate higher than baseline'),
    (10, True, lambda i: i < 9, 'no detectable change'),
    (10, True, lambda i: i < 6, 'pass rate lower than baseline')])  # Wilson intervals overlap; Newcombe excludes 0
def test_quality_verdicts(tmp_path, n, base, day1, verdict):
    home, f = quality_home(tmp_path, n, base, day1)
    d = rep(home, tasks=outcomes.load_tasks([f]))
    flagged = next(x for x in d['days'] if x['day'] == iso(1))
    q = flagged['quality']
    assert q['verdict'] == verdict and q['tasks'] == n and q['baseline']['tasks'] == 18
    assert (q['wilson95'] is None) == (n == 0) and 'quality held' not in json.dumps(d)
    assert f"quality {iso(1)}" in anomalies.render(d) and 'quality' not in rep(home)['days'][-1]
    assert d['outcomes']['tasks'] == 19 + n
    if verdict not in ('no quality data', 'too few tasks'):
        lo, hi = q['difference_ci95']
        assert lo <= q['difference'] <= hi and (hi < 0 if 'lower' in verdict else lo > 0 if 'higher' in verdict else lo <= 0 <= hi)


def test_newcombe_excludes_zero_where_wilson_intervals_overlap(tmp_path):
    home, f = quality_home(tmp_path, 10, True, lambda i: i < 6)
    q = next(x for x in rep(home, tasks=outcomes.load_tasks([f]))['days'] if x['day'] == iso(1))['quality']
    assert q['wilson95'][1] >= q['baseline']['wilson95'][0]  # Wilson non-overlap would say 'no detectable change'
    assert q['verdict'] == 'pass rate lower than baseline' and q['difference_ci95'][1] < 0


def test_quality_only_on_high_flagged_days_and_cli(tmp_path, capsys):
    home, f = quality_home(tmp_path, 10, True, lambda i: False)
    assert main(['anomalies', '--home', str(home), '--outcomes', str(f), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert [x['day'] for x in d['days'] if 'quality' in x] == [iso(1)]
    assert main(['anomalies', '--home', str(home), '--outcomes', str(tmp_path / 'missing.jsonl')]) == 3
    assert 'tokenscope anomalies' in capsys.readouterr().err


def test_weekly_project_is_not_flagged_every_use_but_a_10x_day_is(tmp_path):
    def build(root, spike):
        home = root / 'hermes'
        db = home / 'tokenscope' / 'ledger.sqlite3'
        sids = []
        for i in range(10):
            k = 1 + 7 * i
            sids.append(f'w{k}')
            add(db, k, 100_000 if spike and k == 1 else 10_000 + 100 * (i % 3), sid=f'w{k}')
        with sqlite3.connect(home / 'state.db') as c:
            c.execute('CREATE TABLE sessions (id, model, cwd, git_repo_root, parent_session_id)')
            c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', [(s, None, None, 'C:/work/weekly', None) for s in sids])
        return home
    proj_alerts = lambda d: [a for a in d['alerts'] if a['scope'] == 'project']  # the whole-ledger day series is weekly too
    quiet = rep(build(tmp_path / 'a', False), by_project=True)  # default min_baseline 7 > 4 active weeks in 28 days
    p = quiet['projects'][0]
    assert p['days'] == [] and p['active_baseline_days'] == 4 and p['idle_days'] > 20 and p['days_scored'] == 0
    assert not proj_alerts(quiet)
    still = rep(build(tmp_path / 'b', False), by_project=True, min_baseline=4)
    assert still['projects'][0]['days'] == [] and not proj_alerts(still)
    spiked = rep(build(tmp_path / 'c', True), by_project=True, min_baseline=4)
    assert [x['day'] for x in spiked['projects'][0]['days']] == [iso(1)] and proj_alerts(spiked)
    too_few = rep(build(tmp_path / 'd', True), by_project=True)  # only 4 active weeks: not enough active history
    assert not proj_alerts(too_few)


def test_deeply_nested_json_exits_3_and_oversize_config_exits_3(tmp_path, capsys):
    home = project_home(tmp_path)
    cfg = home / 'tokenscope' / 'anomalies.json'
    cfg.write_text('[' * 100_000, encoding='utf-8')
    assert main(['anomalies', '--home', str(home)]) == 3 and str(cfg) in capsys.readouterr().err
    cfg.write_text('{"projects": {}, "x": "' + 'a' * (1 << 20) + '"}', encoding='utf-8')
    assert main(['anomalies', '--home', str(home)]) == 3 and 'larger than' in capsys.readouterr().err
    cfg.unlink()
    f = tmp_path / 'deep.jsonl'
    f.write_text('[' * 100_000, encoding='utf-8')
    assert main(['anomalies', '--home', str(home), '--outcomes', str(f)]) == 3
    assert 'config error' in capsys.readouterr().err


def test_active_baseline_days_ignores_a_trailing_idle_day(tmp_path):
    home = tmp_path / 'hermes'
    db = home / 'tokenscope' / 'ledger.sqlite3'
    sids = []
    for i in range(10):
        k = 2 + 7 * i  # the most recent day (1 day ago) is idle
        sids.append(f'w{k}')
        add(db, k, 10_000 + 100 * (i % 3), sid=f'w{k}')
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('CREATE TABLE sessions (id, model, cwd, git_repo_root, parent_session_id)')
        c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', [(s, None, None, 'C:/work/weekly', None) for s in sids])
    p = rep(home, by_project=True)['projects'][0]
    assert p['active_baseline_days'] == 4 and p['idle_days'] > 20
