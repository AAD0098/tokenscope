import datetime
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tokenscope.attrib import project_key
from tokenscope.cli import main
from tokenscope.core import record
from tokenscope.summary import build, calendar_bounds, context_meter, diff_metrics, digest_metrics

NOW = time.time()
ROOT = Path(__file__).resolve().parents[1]
HOME_DIR = 'C:/Users/example'


def call(db, n, sid, start, end, inp, write=0, read=0, out=10, **extra):
    usage = {'input_tokens': inp - read - write, 'cache_read_tokens': read, 'cache_write_tokens': write,
             'output_tokens': out, 'prompt_tokens': inp}
    assert record(db, 'post_api_request', {'api_request_id': f'r{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': end, 'usage': usage, 'provider': 'p', **extra})


def make_home(tmp_path):
    home = tmp_path / 'hermes'
    (home / 'profiles' / 'coder').mkdir(parents=True)
    t = NOW - 600
    call(home / 'tokenscope' / 'ledger.sqlite3', 1, 'hub', t, t + 1, 1000, write=1000)
    call(home / 'tokenscope' / 'ledger.sqlite3', 2, 'hub', t + 10, t + 11, 50_000, write=40_000)
    call(home / 'profiles' / 'coder' / 'tokenscope' / 'ledger.sqlite3', 3, 'kid', t + 20, t + 21, 130_000, model='m')
    call(home / 'profiles' / 'coder' / 'tokenscope' / 'ledger.sqlite3', 4, 'solo', t + 30, t + 31, 100)
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('CREATE TABLE sessions (id, model, cwd, git_repo_root, parent_session_id)')
        c.execute('CREATE TABLE messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,'
                  ' active INTEGER DEFAULT 1, id INTEGER PRIMARY KEY AUTOINCREMENT)')
        c.executemany('INSERT INTO sessions VALUES (?,?,?,?,?)', [
            ('hub', 'opus', 'C:\\Users\\example', None, None), ('kid', 'sonnet', 'C:\\x\\proj', 'C:\\x\\proj', 'hub'),
            ('solo', 'sonnet', 'C:\\Users\\example', None, None)])
        rd = json.dumps([{'id': 'c1', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'C:\\a\\f.py'})}}])
        msgs = [('hub', 'assistant', '', None, rd, None, t), ('hub', 'tool', 'x' * 400, 'c1', None, 'read_file', t + 1),
                ('hub', 'assistant', '', None, rd.replace('c1', 'c2'), None, t + 2),
                ('hub', 'tool', 'x' * 400, 'c2', None, 'read_file', t + 3),
                ('hub', 'assistant', 'secret reply', None, None, None, t + 4),
                ('hub', 'tool', 'y' * 100_000, 'c3', None, 'mcp__cce__search', t + 5), ('hub', 'assistant', '', None, None, None, t + 6)]
        c.executemany('INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp)'
                      ' VALUES (?,?,?,?,?,?,?)', msgs)
    return home


def run(capsys, home, *args):
    assert main([*args, '--home', str(home), '--json']) == 0
    return json.loads(capsys.readouterr().out)


def test_tools_projects_waste(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: Path(HOME_DIR)))  # fixtures use a fixed home folder
    home = make_home(tmp_path)
    tools = {t['tool']: t for t in run(capsys, home, 'tools')['tools']}
    assert tools['read_file']['calls'] == 2 and tools['read_file']['result_tokens'] == 200
    assert tools['read_file']['reread_tokens'] == 100 * 3 + 100 * 2  # later assistant turns after each result
    assert tools['mcp:cce']['result_tokens'] == 25_000 and tools['mcp:cce']['reread_tokens'] == 25_000
    projects = run(capsys, home, 'projects')
    names = {p['project']: p for p in projects['projects']}
    assert names['no project (home folder)']['sessions'] == 2 and names['proj']['sessions'] == 1
    assert projects['delegation_trees'][0]['sessions'] == 2  # hub + child across profiles
    waste = {w['kind']: w for w in run(capsys, home, 'waste')['findings']}
    assert waste['repeated_file_reads']['tokens'] == 100 and waste['results_over_20k_tokens']['count'] == 1
    assert 'idle_gap_cache_rebuilds' not in waste  # the only rebuild had a 9s gap
    only = run(capsys, home, 'projects', '--profile', 'coder')
    assert sum(p['sessions'] for p in only['projects']) == 2


def test_summary_context_windows_privacy(tmp_path, capsys):
    home = make_home(tmp_path)
    d = build(home, days=1, now=NOW, home_dir=HOME_DIR)
    assert d['calls'] == 4 and d['label'] == 'proxy, not billing'
    m = context_meter(home)
    assert m['context_tokens'] == 100 and m['status'] == 'ok' and len(str(m['session'])) == 8
    big = context_meter(home, ['coder'])
    assert big['profile'] == 'coder'
    w = run(capsys, home, 'windows', '--limit-5h', '1000000')
    assert w['routes']['p']['5h']['pct_of_limit'] != 'unknown' and w['routes']['p']['week']['limit'] == 'unknown'
    for cmd in ('today', 'week', 'tools', 'waste', 'projects', 'windows', 'context'):
        out = json.dumps(run(capsys, home, cmd))
        assert '"hub"' not in out and 'secret reply' not in out
    assert main(['today', '--home', str(home)]) == 0
    assert len(capsys.readouterr().out.splitlines()) <= 40


def test_digest_diff_same_profiles(tmp_path):
    home = make_home(tmp_path)
    tomorrow = NOW + 86400  # digests cover full local days only, so look back from tomorrow
    base = digest_metrics(home, None, 2, tomorrow)
    cur = digest_metrics(home, ['coder'], 2, tomorrow)
    d = diff_metrics(base, cur)
    assert d['common_profiles'] == 1 and d['excluded'] == ['default']
    assert d['baseline_per_day'] == d['current_per_day']


def add_messages(home, rows, summary_col=False):
    with sqlite3.connect(home / 'state.db') as c:
        if summary_col:
            c.execute('ALTER TABLE messages ADD COLUMN _compressed_summary INTEGER NOT NULL DEFAULT 0')
        c.executemany('INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp)'
                      ' VALUES (?,?,?,?,?,?,?)', rows)


def test_module_entry_point():
    assert subprocess.run([sys.executable, '-m', 'tokenscope', '--help'], capture_output=True, cwd=ROOT).returncode == 0
    assert 'tokenscope.cli:main' in (ROOT / 'pyproject.toml').read_text()


def test_unreferenced_large_results_heuristic(tmp_path, capsys):
    home = make_home(tmp_path)
    t = NOW - 300
    mk = lambda n: ' '.join(f'src/{n}_{i}.py build-9f3a{i:04d}' for i in range(40)) * 100  # >20K tokens, identifiable
    listing, other = mk('alpha'), mk('beta')
    add_messages(home, [
        ('solo', 'assistant', '', None, None, None, t), ('solo', 'tool', listing, 'u1', None, 'terminal', t + 1),
        ('solo', 'assistant', 'unrelated answer', None, None, None, t + 2),
        ('solo', 'assistant', '', None, None, None, t + 3), ('solo', 'tool', other, 'u2', None, 'terminal', t + 4),
        ('solo', 'assistant', 'now editing src/beta_7.py', None, None, None, t + 5)])
    w = {f['kind']: f for f in run(capsys, home, 'waste')['findings']}
    f = w['unreferenced_large_results_heuristic']
    assert f['count'] == 1 and f['heuristic'] is True  # u1 never referenced; u2 shares beta_7.py with a later reply
    assert main(['waste', '--home', str(home)]) == 0 and 'heuristic' in capsys.readouterr().out


def test_compression_boundary_stops_reread_count(tmp_path, capsys):
    home = make_home(tmp_path)
    t = NOW - 200
    add_messages(home, [
        ('kid', 'assistant', '', None, None, None, t), ('kid', 'tool', 'z' * 400, 'k1', None, 'terminal', t + 1),
        ('kid', 'assistant', '', None, None, None, t + 2), ('kid', 'user', 'summary', None, None, None, t + 3),
        ('kid', 'assistant', '', None, None, None, t + 4), ('kid', 'assistant', '', None, None, None, t + 5)], summary_col=True)
    with sqlite3.connect(home / 'state.db') as c:
        c.execute("UPDATE messages SET _compressed_summary = 1 WHERE content = 'summary'")
    tools = {x['tool']: x for x in run(capsys, home, 'tools')['tools']}
    assert tools['terminal']['reread_tokens'] == 100 * 1 and tools['terminal']['upper_bound_calls'] == 0
    assert tools['read_file']['upper_bound_calls'] == 2  # no boundary in that session: stays an upper bound


def test_multipliers_and_route_limits_from_config(tmp_path, capsys):
    home = make_home(tmp_path)
    base = run(capsys, home, 'windows')['routes']['p']
    assert base['5h']['limit'] == 'unknown'
    (home / 'tokenscope' / 'limits.json').write_text(json.dumps({'routes': {'p': {'5h': 10_000_000}}, 'multipliers': {'opus': 2}}))
    w = run(capsys, home, 'windows')['routes']['p']
    assert w['5h']['limit'] == 10_000_000 and w['5h']['pct_of_limit'] != 'unknown' and w['5h']['used'] > base['5h']['used']
    cli = run(capsys, home, 'windows', '--limit-5h', '5', '--multipliers', '{"opus": 1}')['routes']['p']['5h']
    assert cli['limit'] == 5 and cli['used'] == base['5h']['used']  # CLI overrides config
    assert build(home, days=1, now=NOW)['windows']['p']['5h']['limit'] == 10_000_000


def test_calendar_windows():
    now = datetime.datetime(2026, 12, 9, 15, 0).timestamp()  # a Wednesday
    d = lambda ts: datetime.datetime.fromtimestamp(ts)
    assert d(calendar_bounds(1, now)[0]) == datetime.datetime(2026, 12, 9) and d(calendar_bounds(1, now)[1]) == datetime.datetime(2026, 12, 8)
    assert d(calendar_bounds(7, now)[0]) == datetime.datetime(2026, 12, 7) and d(calendar_bounds(7, now)[1]) == datetime.datetime(2026, 11, 30)


def test_calendar_flag_and_unmatched_line(tmp_path, capsys):
    home = make_home(tmp_path)
    assert 'unmatched' not in capsys.readouterr().out
    assert main(['projects', '--home', str(home)]) == 0 and 'unmatched sessions' not in capsys.readouterr().out
    call(home / 'tokenscope' / 'ledger.sqlite3', 9, 'ghost', NOW - 100, NOW - 99, 500)
    assert main(['projects', '--home', str(home)]) == 0
    assert 'unmatched sessions: 1' in capsys.readouterr().out
    assert main(['today', '--calendar', '--home', str(home)]) == 0
    assert 'so far' in capsys.readouterr().out


def test_meter_uses_total_prompt_with_cache_and_latest_profile(tmp_path, capsys):
    home = tmp_path / 'hermes'
    old, new = home / 'tokenscope' / 'ledger.sqlite3', home / 'profiles' / 'coder' / 'tokenscope' / 'ledger.sqlite3'
    call(old, 1, 'a', NOW - 100, NOW - 99, 5000)
    call(new, 2, 'b', NOW - 50, NOW - 49, 130_000, read=100_000, write=20_000)  # 10K uncached, 130K prompt
    call(new, 3, 'c', NOW - 10, NOW - 9, 7)
    m = context_meter(home)
    assert m['profile'] == 'coder' and m['context_tokens'] == 7
    assert context_meter(home, ['default'])['context_tokens'] == 5000
    call(new, 5, 'b', NOW + 1, NOW + 2, 130_000, read=100_000, write=20_000)
    m = context_meter(home)  # total prompt (uncached + cache read + cache write), not the 10K uncached part
    assert m['context_tokens'] == 130_000 and m['status'] == 'handoff soon'
    assert main(['context', '--home', str(home)]) == 0
    assert 'profile coder' in capsys.readouterr().out


def test_null_started_at_rows_ignored(tmp_path):
    home = make_home(tmp_path)
    with sqlite3.connect(home / 'tokenscope' / 'ledger.sqlite3') as c:
        c.execute("UPDATE requests SET started_at = NULL WHERE request_id = 'r1'")
    assert build(home, days=1, now=NOW)['calls'] == 3


def test_projects_case_normalised_and_days_validated(tmp_path, capsys):
    assert project_key(dict(root='C:\\X\\Proj', cwd=None), HOME_DIR) == project_key(dict(root=None, cwd='c:/x/proj'), HOME_DIR)
    home = make_home(tmp_path)
    for bad in ('0', '-1', 'x'):
        with pytest.raises(SystemExit):
            main(['tools', '--home', str(home), '--days', bad])
    capsys.readouterr()


def test_text_output_bound_and_background_budget(tmp_path, capsys):
    home = make_home(tmp_path)
    assert main(['tools', '--home', str(home)]) == 0
    assert 'upper bound for 3/3 results' in capsys.readouterr().out
    (home / 'tokenscope').mkdir(exist_ok=True)
    (home / 'tokenscope' / 'limits.json').write_text(json.dumps({'routes': {'p': {'5h': 1_000_000}}}))
    assert main(['today', '--home', str(home)]) == 0
    assert 'background budget used 5h' in capsys.readouterr().out
    (home / 'tokenscope' / 'limits.json').unlink()
    assert main(['today', '--home', str(home)]) == 0
    out = capsys.readouterr().out
    assert 'background budget' not in out and 'unknown%' not in out and '% of its peak 5h total in the last 7d of data' in out


def test_bad_config_types_dropped(tmp_path, capsys):
    home = make_home(tmp_path)
    bad = ({'routes': [1], 'multipliers': 'x'},
           {'routes': {'p': 5, 'q': {'5h': 'big', 'week': True}}, 'multipliers': {'opus': 'x'}}, [1])
    for cfg in bad:
        (home / 'tokenscope').mkdir(exist_ok=True)
        (home / 'tokenscope' / 'limits.json').write_text(json.dumps(cfg))
        assert run(capsys, home, 'windows')['routes']['p']['5h']['limit'] == 'unknown'
        assert main(['today', '--home', str(home)]) == 0
        capsys.readouterr()


def test_threshold_passthrough_and_word_boundary(tmp_path, capsys):
    home = make_home(tmp_path)
    t = NOW - 300
    body = ' '.join(f'src/gamma_{i}.py build-7c1d{i:04d}' for i in range(40)) * 10  # ~ 4K tokens
    add_messages(home, [
        ('solo', 'assistant', '', None, None, None, t), ('solo', 'tool', body, 'w1', None, 'terminal', t + 1),
        ('solo', 'assistant', 'edit data_gamma_7.py.bak and xgamma_8.py', None, None, None, t + 2)])
    findings = lambda *a: {f['kind'] for f in run(capsys, home, 'waste', *a)['findings']}
    assert 'unreferenced_large_results_heuristic' not in findings()  # below the default 20K
    assert 'unreferenced_large_results_heuristic' in findings('--threshold', '1000')  # substring-only hits do not count


def test_state_db_untouched_and_corrupt_or_old_schema(tmp_path, capsys):
    home = make_home(tmp_path)
    state = home / 'state.db'
    before = hashlib.sha256(state.read_bytes()).hexdigest()
    for cmd in ('tools', 'projects', 'waste', 'today'):
        run(capsys, home, cmd)
    assert hashlib.sha256(state.read_bytes()).hexdigest() == before
    (home / 'profiles' / 'coder' / 'state.db').write_bytes(b'not a database' * 100)  # corrupt
    with sqlite3.connect(state) as c:  # messages without active/_compressed_summary
        c.execute('DROP TABLE messages')
        c.execute('CREATE TABLE messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp, id INTEGER)')
    for cmd in ('tools', 'projects', 'waste', 'today', 'context'):
        run(capsys, home, cmd)  # fails soft, exit 0


def digest(*args):
    return subprocess.run([sys.executable, str(ROOT / 'scripts' / 'tokenscope_digest.py'), *args],
                          capture_output=True, text=True)


def test_digest_script_paths_atomic_and_bad_baseline(tmp_path):
    home, out = make_home(tmp_path), tmp_path / 'reports'
    r = digest('--home', str(home), '--out', str(out), '--pin')
    assert r.returncode == 0, r.stderr
    report = Path(r.stdout.strip())
    assert report.parent == out and report.exists() and (out / 'baseline.json').exists()
    assert not list(out.glob('*.tmp')) and 'No baseline pinned' in report.read_text(encoding='utf-8')
    for junk in ('{not json', '[1]', '{"days": 0, "profiles": {}}', '{"days": 7}'):
        (out / 'baseline.json').write_text(junk)
        r = digest('--home', str(home), '--out', str(out))
        assert r.returncode == 0, r.stderr
        assert 'baseline unreadable' in Path(r.stdout.strip()).read_text(encoding='utf-8')
    (out / 'baseline.json').write_text(json.dumps(digest_metrics(home, None, 7, NOW)))
    r = digest('--home', str(home), '--out', str(out))
    assert 'no multipliers' in Path(r.stdout.strip()).read_text(encoding='utf-8')
    assert digest('--days', '0').returncode == 2


def test_today_multipliers_flag_wins_over_config(tmp_path, capsys):
    home = make_home(tmp_path)
    base = run(capsys, home, 'today')['weighted']
    (home / 'tokenscope' / 'limits.json').write_text(json.dumps({'multipliers': {'opus': 2}}))
    cfg = run(capsys, home, 'today')['weighted']
    flag = run(capsys, home, 'today', '--multipliers', '{"opus": 1}')['weighted']
    assert cfg > base and flag == base


def test_limit_and_threshold_validated(tmp_path):
    for flag in ('--limit-5h', '--limit-week'):
        for bad in ('0', '-5', 'x', '1.5', 'inf'):
            with pytest.raises(SystemExit):
                main(['windows', '--home', str(tmp_path), flag, bad])
    for bad in ('0', '-1'):
        with pytest.raises(SystemExit):
            main(['waste', '--home', str(tmp_path), '--threshold', bad])


def test_tool_results_without_active_column(tmp_path):
    from tokenscope.sources import load_tool_results
    home = make_home(tmp_path)
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('ALTER TABLE messages DROP COLUMN active')
    assert any(r['tool'] == 'read_file' for r in load_tool_results(home))


def test_ledger_total_prompt_is_sum_and_mismatch_dropped(tmp_path):
    db = tmp_path / 'l.sqlite3'
    call(db, 1, 's', 1, 2, 130_000, read=100_000, write=20_000)
    assert record(db, 'post_api_request', {'api_request_id': 'bad', 'session_id': 's', 'started_at': 3, 'ended_at': 4,
                                           'usage': {'input_tokens': 1, 'cache_read_tokens': 1, 'cache_write_tokens': 1,
                                                     'output_tokens': 1, 'prompt_tokens': 99}})
    with sqlite3.connect(db) as c:
        ok = c.execute("SELECT input_tokens FROM requests WHERE request_id = 'r1'").fetchone()[0]
        bad = c.execute("SELECT input_tokens FROM requests WHERE request_id = 'bad'").fetchone()[0]
    assert ok == 100_000 + 20_000 + 10_000 and bad is None


def test_digest_write_unique_tmp_and_cleanup(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location('digest_script', ROOT / 'scripts' / 'tokenscope_digest.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = tmp_path / 'r.md'
    mod._write(target, 'x')
    assert target.read_text() == 'x' and [p.name for p in tmp_path.iterdir()] == ['r.md']
    monkeypatch.setattr(mod.os, 'replace', lambda *a: (_ for _ in ()).throw(OSError('boom')))
    with pytest.raises(OSError):
        mod._write(target, 'y')
    assert [p.name for p in tmp_path.iterdir()] == ['r.md']


def test_command_family_wrappers_separators_keywords_and_allowlist():
    from tokenscope.sources import FAMILIES, command_family as f
    cases = [('sudo -E git log', 'git'), ('sudo cat /etc/x', 'cat'), ('env A=1 B=2 cce index', 'cce'), ('nohup python3 x.py &', 'python3'),
             ('bash -lc "cd x && rg foo | head"', 'rg'), ("sh -c 'git status'", 'git'),
             ('powershell -NoProfile -Command "git status"', 'git'), ('pwsh -c "gh pr list"', 'gh'),
             ('for f in a b; do cce search $f; done', 'cce'), ('while true; do sleep 1; done', 'sleep'), ('for i in 1 2', 'shell loop'),
             ('if [ -f a ]; then rg x; fi', 'rg'), ('ls || echo no', 'ls'), ('ls | grep x', 'ls'), ('cd /x; ls', 'ls'), ('git status;ls', 'git'),
             ('ghp_ABCsecret123 --flag', 'other'), ('sk-live-9999 x', 'other'), ('for x in 1; do ghp_ABCsecret123 $x; done', 'other'),
             ('bash script.sh', 'bash'), ('sudo', 'other'), ("echo 'unbalanced", 'other')]
    for cmd, want in cases:
        assert f(cmd) == want, cmd
    assert all(f(c) in FAMILIES | {'other'} for c, _ in cases)


def test_none_and_empty_call_ids_are_skipped(tmp_path):
    home = make_home(tmp_path)
    with sqlite3.connect(home / 'state.db') as c:
        tc = json.dumps([{'id': None, 'call_id': '', 'function': {'name': 'terminal', 'arguments': json.dumps({'command': 'git log'})}},
                         {'id': None, 'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'C:\\a\\z.py'})}}])
        c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) VALUES ('hub','assistant','',NULL,?,NULL,?)", (tc, NOW - 400))
        c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) VALUES ('hub','tool',?,NULL,NULL,'terminal',?)", ('z' * 400, NOW - 399))
    from tokenscope.sources import load_tool_results
    term = [r for r in load_tool_results(home) if r['tool'] == 'terminal']
    assert term and term[0]['family'] == 'other' and term[0]['path'] is None  # a NULL tool_call_id never matches a None key


def test_terminal_families(tmp_path, capsys):
    from tokenscope.sources import command_family
    for cmd, want in [('cce search "x"', 'cce'), ('cd C:/a && git status', 'git'), ('FOO=1 python3 -m pytest', 'python3'),
                      (r'C:\Py\python.EXE x', 'python'), ('', 'other'), ('"/usr/bin/gh" pr', 'gh'), (None, 'other'), ('$(x)', 'other')]:
        assert command_family(cmd) == want, cmd
    home = make_home(tmp_path)
    with sqlite3.connect(home / 'state.db') as c:
        for i, cmd in enumerate(['cce search secret-arg', 'git log', 'cce index']):
            tc = json.dumps([{'id': f't{i}', 'function': {'name': 'terminal', 'arguments': json.dumps({'command': cmd})}}])
            c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) "
                      "VALUES ('hub','assistant','',NULL,?,NULL,?)", (tc, NOW - 500 + i))
            c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) "
                      "VALUES ('hub','tool',?,?,NULL,'terminal',?)", ('z' * 400, f't{i}', NOW - 500 + i + .5))
    data = run(capsys, home, 'tools', '--terminal')
    fam = {f['family']: f for f in data['terminal_families']}
    assert fam['cce']['calls'] == 2 and fam['cce']['result_tokens'] == 200 and fam['git']['calls'] == 1
    assert data['cce_calls'] == 3 and data['cce_calls_mcp'] == 1  # 2 terminal + mcp:cce
    assert 'secret-arg' not in json.dumps(data)
    assert main(['tools', '--terminal', '--home', str(home)]) == 0 and 'terminal:cce' in capsys.readouterr().out


def test_command_family_cmd_c_and_option_values():
    from tokenscope.sources import command_family as f
    assert f('cmd /c git status') == 'git' and f('cmd.exe /C "pytest -q"') == 'pytest' and f('cmd /k echo hi') == 'echo' and f('cmd') == 'cmd'
    assert f('sudo -u deploy git pull') == 'git' and f('sudo -u deploy -g ops cat x') == 'cat' and f('env -u FOO python3 x.py') == 'python3'
    assert f('sudo -E git log') == 'git' and f('sudo -u') == 'other' and f('nice -n 5 make') == 'make'


def test_cmd_scan_stops_at_separator_and_secrets_never_leak():
    import json
    from tokenscope.sources import FAMILIES, command_family as f
    assert f('cmd && foo /C bar') == 'cmd' and f('cmd /q /d /c git status') == 'git' and f('cmd /v:on /c git x') == 'git' and f('cmd foo /c git') == 'cmd'
    assert f('dash -x') == 'other'  # a shell outside the allow-list is never reported by name
    for cmd in ['cmd /c sk-XXXX', 'cmd /c "sk-XXXX arg"', 'sudo -u sk-XXXX', 'env -S sk-XXXX', 'cmd /c sk-XXXX && sk-XXXX', 'bash -c sk-XXXX', 'sudo -u sk-XXXX git']:
        got = f(cmd)
        assert got in FAMILIES | {'other'} and 'sk-XXXX' not in json.dumps(got), cmd
    assert f('cmd /c sk-XXXX') == 'other' and f('cmd /c "sk-XXXX arg"') == 'other' and f('sudo -u sk-XXXX') == 'other' and f('env -S sk-XXXX') == 'other'


def _unknown_call(db, n, sid, start):
    # usage reports only input/output: cache fields (and so the weighted total) are unknown
    assert record(db, 'post_api_request', {'api_request_id': f'u{n}', 'session_id': sid, 'started_at': start,
                                           'ended_at': start + 1, 'usage': {'input_tokens': 9_000_000, 'output_tokens': 7},
                                           'provider': 'p'})


def test_unknown_usage_is_left_out_of_projects_windows_and_digests_not_summed_as_zero(tmp_path, capsys):
    home = make_home(tmp_path)
    db = home / 'tokenscope' / 'ledger.sqlite3'
    known = run(capsys, home, 'projects')
    _unknown_call(db, 1, 'hub', NOW - 300)
    _unknown_call(db, 2, 'ghost', NOW - 290)  # a session whose only call has unknown usage
    proj = run(capsys, home, 'projects')
    assert proj['unknown_usage_rows'] == 2
    hub_before = next(p for p in known['projects'] if p['sessions'] == 2)
    hub = next(p for p in proj['projects'] if p['project'] == hub_before['project'])
    # the known sums do not move (9M input is not added), and the left-out rows are counted
    assert (hub['weighted'], hub['raw_tokens'], hub['unknown_usage_rows']) == (hub_before['weighted'],
                                                                              hub_before['raw_tokens'], 1)
    ghost = next(p for p in proj['projects'] if p['project'].startswith('unmatched'))
    assert ghost['weighted'] is None and ghost['raw_tokens'] is None and ghost['unknown_usage_rows'] == 1
    assert main(['projects', '--home', str(home)]) == 0
    assert 'calls with unknown usage left out' in capsys.readouterr().out

    win = run(capsys, home, 'windows')['routes']['p']['5h']
    assert win['unknown_usage_calls'] == 2
    d = build(home, days=1, now=NOW, home_dir=HOME_DIR)
    assert d['unknown_usage_calls'] == 2 and d['change_pct'] is None
    assert all(w is not None for _, w in d['by_project'])
    tomorrow = NOW + 86400
    m = digest_metrics(home, None, 2, tomorrow)
    assert m['unknown_usage_calls'] == 2 and m['profiles']['default']['unknown_usage_calls'] == 2
    assert m['weighted'] == digest_metrics(make_home(tmp_path / 'clean'), None, 2, tomorrow)['weighted']


def test_load_tool_results_call_in_other_session_and_boundary(tmp_path):
    """A result resolves its path/family from a call recorded in ANOTHER session, and the re-read count stops at a
    compression summary (pins the single-pass loader against the quadratic one it replaced)."""
    from tokenscope import sources
    home = tmp_path / 'h'
    home.mkdir()
    rd = json.dumps([{'id': 'c1', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'C:/a/f.py'})}}])
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('CREATE TABLE messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,'
                  ' _compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1, id INTEGER PRIMARY KEY AUTOINCREMENT)')
        c.executemany('INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,'
                      ' _compressed_summary) VALUES (?,?,?,?,?,?,?,?)', [
            ('zzz', 'assistant', '', None, rd, None, 1, 0),                    # the call lives in a later-sorting session
            ('aaa', 'tool', 'x' * 400, 'c1', None, 'read_file', 2, 0),
            ('aaa', 'assistant', '', None, None, None, 3, 0), ('aaa', 'assistant', '', None, None, None, 4, 0),
            ('aaa', 'user', 'summary', None, None, None, 5, 1),               # boundary
            ('aaa', 'assistant', '', None, None, None, 6, 0),
            ('aaa', 'tool', 'y' * 400, 'c9', None, 'terminal', 7, 0)])
    rows = {r['tool']: r for r in sources.load_tool_results(home)}
    assert rows['read_file']['path'] == 'C:/a/f.py' and rows['read_file']['later_calls'] == 2
    assert rows['read_file']['bounded'] is True
    assert rows['terminal']['later_calls'] == 0 and rows['terminal']['bounded'] is False and rows['terminal']['family'] == 'other'


def test_load_tool_results_same_call_id_in_two_sessions_prefers_own_session(tmp_path):
    import sqlite3
    home = tmp_path / 'h'
    home.mkdir()
    rd = lambda p: json.dumps([{'id': 'call_0', 'function': {'name': 'read_file', 'arguments': json.dumps({'path': p})}}])  # noqa: E731
    with sqlite3.connect(home / 'state.db') as c:
        c.execute('CREATE TABLE messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,'
                  ' id INTEGER PRIMARY KEY AUTOINCREMENT)')
        c.executemany('INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp)'
                      ' VALUES (?,?,?,?,?,?,?)', [
                          ('a', 'assistant', '', None, rd('/a.py'), None, 1), ('a', 'tool', 'x' * 50, 'call_0', None, 'read_file', 2),
                          ('b', 'assistant', '', None, rd('/b.py'), None, 3), ('b', 'tool', 'x' * 50, 'call_0', None, 'read_file', 4)])
    from tokenscope.sources import load_tool_results
    rows = load_tool_results(home, big_tokens=20000)
    assert {r['session']: r['path'] for r in rows} == {'a': '/a.py', 'b': '/b.py'}


def test_load_requests_columns_subset_matches_full_rows(tmp_path):
    from tokenscope import attrib, sources
    home = make_home(tmp_path)
    full = sources.load_requests(home)
    cols = attrib.WASTE_COLUMNS
    part = sources.load_requests(home, columns=cols)
    assert len(part) == len(full) > 0
    assert all(set(r) == {*cols, 'profile'} for r in part)
    assert [{k: r[k] for k in (*cols, 'profile')} for r in full] == part  # same rows, same order
    for bad in (('started_at FROM requests; --',), 'started_at', (), ('kind',), ('started_at', 'no_such_column')):
        with pytest.raises(ValueError):
            sources.load_requests(home, columns=bad)
    # waste_report reads only WASTE_COLUMNS: same findings from the narrow rows
    assert attrib.waste_report(part, []) == attrib.waste_report(full, [])


def test_distinctive_scans_distinct_lines_same_tokens():
    from tokenscope import sources

    def whole_text(text, cap=5000):  # the original: both patterns over the whole text
        found = {t.lower() for rx in (sources._PATHISH, sources._IDISH) for t in rx.findall(text[:400_000]) if len(t) >= 6}
        return sorted(found, key=len, reverse=True)[:cap]

    atoms = ['a.py', 'data.json', 'abc123def456', 'x-1234567890-y', '\n', '\n', '\r\n', ' ', 'foo_bar.c', '-', '.', 'é.txt',
             '1' * 12, 'tok-en-9', 'a' * 70 + '1', '\t', '/usr/lib/libz.so.1', 'ID0123456789']
    import random
    rng = random.Random(7)
    for _ in range(1500):
        t = ''.join(rng.choice(atoms) for _ in range(rng.randint(0, 60)))
        assert sorted(sources.distinctive(t)) == sorted(whole_text(t)), repr(t)
    head = 'keep_me.py\n'  # a file name that straddles the 400,000-char cut: only its first 10 chars are kept
    edge = head + 'x' * (399_990 - len(head) - 1) + '\n' + 'abcdefghij12345.py'
    assert edge.index('abcdefghij12345.py') == 399_990
    assert sources.distinctive(edge) == whole_text(edge) == ['keep_me.py']
    assert 'abcdefghij12345.py' in sources._PATHISH.findall(edge)  # so the cut, not the patterns, dropped it


def test_load_requests_columns_skips_ledger_without_requests_table(tmp_path):
    from tokenscope import sources
    home = make_home(tmp_path)
    broken = home / 'profiles' / 'empty' / 'tokenscope' / 'ledger.sqlite3'
    broken.parent.mkdir(parents=True)
    sqlite3.connect(broken).close()  # a ledger file with no requests table
    rows = sources.load_requests(home, columns=('started_at', 'kind'))
    assert rows and {r['profile'] for r in rows} == {r['profile'] for r in sources.load_requests(home)} - {'empty'}


def test_distinctive_cap_ties_are_deterministic():
    from tokenscope import sources
    tokens = [f'file{i:03d}.py' for i in range(50)]  # 50 equal-length tokens
    a = sources.distinctive(' '.join(tokens), cap=5)
    b = sources.distinctive(' '.join(reversed(tokens)), cap=5)
    assert a == b == tokens[:5]


def test_command_family_cache_matches_uncached_lexing():
    from tokenscope import sources
    cmds = ['git status', 'git status', "echo 'unbalanced", "bash -c 'pytest -q'", 'cd x && npm test', 'FOO=1 python a.py',
            'for f in *; do echo $f; done', 'sudo', '', 'x' * 5000, 'git ' + 'a ' * 3000, r'C:\tools\git.exe log', None, 42]
    sources._family_of.cache_clear()
    for c in cmds * 2:  # second pass is served from the cache
        want = sources._lex_family(c, 0) if isinstance(c, str) else 'other'
        assert sources.command_family(c) == want, c
    assert sources._family_of.cache_info().hits > 0
    assert sources._family_of.cache_info().currsize <= sources._family_of.cache_info().maxsize
    big = 'git ' + 'b ' * 3000  # over _MEMO_MAX_LEN and not used above: lexed every time, never pinned in the cache
    before = sources._family_of.cache_info()
    assert sources.command_family(big) == 'git' and sources.command_family(big) == 'git'
    after = sources._family_of.cache_info()
    assert (after.currsize, after.misses, after.hits) == (before.currsize, before.misses, before.hits)
