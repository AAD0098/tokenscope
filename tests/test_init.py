import json
import os
import sqlite3
import time
from contextlib import closing

import pytest

from tokenscope import claudecode, codex, optimise, sdk, sources
from tokenscope import init as init_mod
from tokenscope.cli import main

T0 = time.time() - 3600


def iso(offset):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(T0 + offset))


def make_claude(root, n=2, age=0):
    d = root / 'projects' / 'proj'
    d.mkdir(parents=True)
    f = d / 's1.jsonl'
    usage = {'input_tokens': 2, 'cache_read_input_tokens': 100, 'cache_creation_input_tokens': 10, 'output_tokens': 5}
    f.write_text('\n'.join(json.dumps({
        'type': 'assistant', 'sessionId': 's1', 'timestamp': iso(i - age * (i == 0)), 'requestId': f'r{i}',
        'message': {'id': f'm{i}', 'model': 'claude-sonnet-4-6', 'usage': usage, 'content': []}}) for i in range(n)),
        encoding='utf-8')
    os.utime(f, (T0, T0))
    return root / 'projects'


def make_codex(root, n=3, age=0):
    d = root / 'sessions' / '2026' / '12' / '17'
    d.mkdir(parents=True)
    f = d / 'rollout-1.jsonl'
    lines = [{'timestamp': iso(0), 'type': 'session_meta', 'payload': {'id': 't1', 'session_id': 't1'}},
             {'timestamp': iso(0), 'type': 'turn_context', 'payload': {'turn_id': 'u1', 'model': 'gpt-x'}}]
    for i in range(n):
        u = {'input_tokens': 100, 'cached_input_tokens': 60, 'output_tokens': 10, 'total_tokens': 110}
        lines.append({'timestamp': iso(i + 1 - age * (i == 0)), 'type': 'token_usage_record',
                      'payload': {'thread_id': 't1', 'session_id': 't1', 'response_id': f'r{i}', 'usage': u}})
    f.write_text('\n'.join(json.dumps(x) for x in lines), encoding='utf-8')
    os.utime(f, (T0, T0))
    return root


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Every directory points into tmp_path: the real user home is never read."""
    for k in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(k, str(tmp_path / 'userhome'))
    for k in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'HERMES_HOME', 'TOKENSCOPE_HOME', 'OPENCODE_DATA_DIR', 'XDG_DATA_HOME'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'localappdata'))
    return tmp_path


def init(env, capsys, *extra):
    code = main(['init', '--home', str(env / 'h'), '--claude-dir', str(env / 'claude' / 'projects'),
                 '--codex-dir', str(env / 'codex'), '--opencode-dir', str(env / 'opencode'), *extra])
    return code, capsys.readouterr().out


def agents(out):
    return {a['agent']: a for a in json.loads(out)['agents']}


def count(home, agent):
    with closing(sqlite3.connect(sdk.ledger_path(home, agent))) as db:
        return db.execute('SELECT COUNT(*) FROM requests').fetchone()[0]


def test_nothing_found(env, capsys):
    code, out = init(env, capsys)
    assert code == 0
    assert 'No agent data found' in out and 'tokenscope init' in out and 'Next' not in out
    assert not (env / 'h').exists()


def test_claude_only(env, capsys):
    make_claude(env / 'claude')
    code, out = init(env, capsys)
    assert code == 0
    assert 'claude-code' in out and '2 new, 2 requests' in out and 'codex       not found' in out
    assert 'tokenscope dashboard' in out
    assert count(env / 'h', 'claude-code') == 2


def test_codex_only(env, capsys):
    make_codex(env / 'codex')
    code, out = init(env, capsys, '--json')
    a = agents(out)
    assert code == 0 and not a['claude-code']['found']
    assert (a['codex']['found'], a['codex']['calls'], a['codex']['ingested'], a['codex']['requests']) == (True, 3, 3, 3)


def test_both_and_exit_code_zero(env, capsys):
    make_claude(env / 'claude')
    make_codex(env / 'codex')
    code, out = init(env, capsys, '--json')
    a = agents(out)
    assert code == 0 and a['claude-code']['requests'] == 2 and a['codex']['requests'] == 3
    assert a['hermes']['found'] is False


def test_hermes_ledger_is_detected(env, capsys):
    sdk.record_many([{'agent': 'x', 'event_id': 'e1', 'started_at': T0, 'model': 'm', 'provider': 'p',
                      'outcome': 'success', 'input_tokens': 1, 'output_tokens': 1}], env / 'h')
    # an SDK agent ledger is not a Hermes profile, so Hermes stays not found
    assert agents(init(env, capsys, '--json')[1])['hermes']['found'] is False
    ledger = env / 'h' / 'tokenscope' / 'ledger.sqlite3'
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(ledger)) as db:
        db.execute('CREATE TABLE requests (id INTEGER)')
        db.execute('INSERT INTO requests VALUES (1)')
        db.commit()
    h = agents(init(env, capsys, '--json')[1])['hermes']
    assert (h['found'], h['requests'], h['ledgers']) == (True, 1, 1)


def _snapshot(root):
    # A SQLite WAL reader (even mode=ro, as every read command uses) updates the -shm index: that is not a data write.
    return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob('*') if not p.name.endswith('-shm')}


def test_dry_run_writes_nothing_anywhere(env, capsys):
    make_claude(env / 'claude')
    make_codex(env / 'codex')
    before = _snapshot(env)
    code, out = init(env, capsys, '--dry-run', '--json')
    a = agents(out)
    assert code == 0 and (a['claude-code']['calls'], a['codex']['calls']) == (2, 3)
    assert a['claude-code']['ingested'] is None and a['codex']['ingested'] is None
    assert (a['claude-code']['requests'], a['codex']['requests']) == (0, 0)  # no ledger yet: a known 0
    assert 'dry run' in init(env, capsys, '--dry-run')[1]
    assert _snapshot(env) == before  # no ledger, checkpoint, hooks dir or other file created or touched


def test_dry_run_after_a_real_run_reports_the_ledger_not_new_rows(env, capsys):
    make_claude(env / 'claude')
    make_codex(env / 'codex')
    init(env, capsys)
    before = _snapshot(env)
    a = agents(init(env, capsys, '--dry-run', '--json')[1])
    assert _snapshot(env) == before  # no checkpoint or ledger write on a dry run over an existing ledger
    assert (a['claude-code']['ingested'], a['codex']['ingested']) == (None, None)
    assert (a['claude-code']['requests'], a['codex']['requests']) == (2, 3)
    text = init(env, capsys, '--dry-run')[1]
    assert '2 already in its ledger' in text and 'would ingest' not in text


def test_second_run_adds_no_duplicates(env, capsys):
    make_claude(env / 'claude')
    make_codex(env / 'codex')
    init(env, capsys)
    a = agents(init(env, capsys, '--json')[1])
    assert a['claude-code']['ingested'] == a['codex']['ingested'] == 0
    assert (count(env / 'h', 'claude-code'), count(env / 'h', 'codex')) == (2, 3)


def test_json_shape_and_only_json_on_stdout(env, capsys):
    make_claude(env / 'claude')
    _, out = init(env, capsys, '--json')
    data = json.loads(out)  # raises if anything else is on stdout
    assert data['schema'] == 'tokenscope.init.v1' and data['dry_run'] is False
    assert [a['agent'] for a in data['agents']] == ['hermes', 'claude-code', 'codex', 'opencode']
    keys = {'agent', 'found', 'path', 'calls', 'ingested', 'requests', 'ledgers', 'unreadable', 'error'}
    assert all(set(a) == keys for a in data['agents'])


def test_one_failure_does_not_stop_the_other(env, capsys, monkeypatch):
    make_claude(env / 'claude')
    make_codex(env / 'codex')

    def boom(*a, **k):
        raise sqlite3.OperationalError('SECRETMARKER')

    monkeypatch.setattr(claudecode, 'ingest', boom)
    code, out = init(env, capsys, '--json')
    a = agents(out)
    assert code == 0 and a['claude-code']['error'] == 'OperationalError' and 'SECRETMARKER' not in out
    assert a['codex']['error'] is None and a['codex']['requests'] == 3
    monkeypatch.setattr(codex, 'ingest', boom)
    text = init(env, capsys)[1]
    assert 'error: OperationalError' in text and 'SECRETMARKER' not in text


def test_since_is_passed_through(env, capsys):
    make_claude(env / 'claude', age=3 * 86400)  # first call 3 days old
    make_codex(env / 'codex', age=3 * 86400)
    a = agents(init(env, capsys, '--dry-run', '--since', '1', '--json')[1])
    assert (a['claude-code']['calls'], a['codex']['calls']) == (1, 2)
    a = agents(init(env, capsys, '--dry-run', '--json')[1])
    assert (a['claude-code']['calls'], a['codex']['calls']) == (2, 3)


def test_next_commands_quote_a_home_with_spaces(env, capsys):
    make_codex(env / 'codex')
    home = env / 'my home'
    assert main(['init', '--home', str(home), '--claude-dir', str(env / 'claude' / 'projects'),
                 '--codex-dir', str(env / 'codex'), '--dry-run']) == 0
    out = capsys.readouterr().out
    assert f'tokenscope dashboard --home "{home.as_posix()}" - ' in out
    claude = init_mod._quote(env / 'claude' / 'projects')
    assert f'tokenscope init --home "{home.as_posix()}" --claude-dir {claude} --codex-dir ' in out


def test_hermes_probe_failure_does_not_stop_the_agents(env, capsys, monkeypatch):
    make_claude(env / 'claude')
    make_codex(env / 'codex')

    def boom(*a, **k):
        raise PermissionError('SECRETMARKER')

    monkeypatch.setattr(sources, 'profile_dirs', boom)
    code, out = init(env, capsys, '--json')
    a = agents(out)
    assert code == 0 and a['hermes']['error'] == 'PermissionError' and 'SECRETMARKER' not in out
    assert (a['claude-code']['requests'], a['codex']['requests']) == (2, 3)


def test_unresolvable_home_is_reported_on_every_line(env, capsys, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('SECRETMARKER')

    monkeypatch.setattr(sources, 'hermes_home', boom)
    assert main(['init']) == 0
    out = capsys.readouterr().out
    assert out.count('error: RuntimeError') == 4 and 'SECRETMARKER' not in out
    assert 'could not be read' in out and 'No agent data found' not in out


def test_partial_hermes_total_says_at_least(env, capsys):
    good = env / 'h' / 'tokenscope' / 'ledger.sqlite3'
    bad = env / 'h' / 'profiles' / 'p2' / 'tokenscope' / 'ledger.sqlite3'
    for p in (good, bad):
        p.parent.mkdir(parents=True)
    with closing(sqlite3.connect(good)) as db:
        db.execute('CREATE TABLE requests (id INTEGER)')
        db.execute('INSERT INTO requests VALUES (1)')
        db.commit()
    bad.write_bytes(b'not a database' * 100)
    h = agents(init(env, capsys, '--json')[1])['hermes']
    assert (h['requests'], h['unreadable'], h['ledgers']) == (1, 1, 2)
    assert 'at least 1 requests (1 ledger(s) could not be read)' in init(env, capsys)[1]


def test_default_dirs_come_from_the_environment(env, capsys, monkeypatch):
    make_claude(env / 'cfg')
    make_codex(env / 'cx')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(env / 'cfg'))
    monkeypatch.setenv('CODEX_HOME', str(env / 'cx'))
    monkeypatch.setenv('TOKENSCOPE_HOME', str(env / 'th'))
    assert main(['init', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    a = {e['agent']: e for e in data['agents']}
    assert data['home'] == str(env / 'th')
    assert (a['claude-code']['path'], a['codex']['path']) == (str(env / 'cfg' / 'projects'), str(env / 'cx'))
    assert (a['claude-code']['requests'], a['codex']['requests']) == (2, 3)


OPENCODE_SCHEMA = """CREATE TABLE session_v2 (id text PRIMARY KEY, project_id text NOT NULL, slug text NOT NULL,
    directory text NOT NULL, version text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL);
CREATE TABLE session_message (id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL,
    seq integer NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
CREATE TABLE session_part (message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL,
    type text NOT NULL, call_id text, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);"""


def make_opencode(root, n=4):
    root.mkdir(parents=True)
    rows = []
    for i in range(n):
        ms = int((T0 + i) * 1000)
        data = {'time': {'created': ms, 'completed': ms + 500}, 'model': {'providerID': 'p', 'id': 'm'},
                'tokens': {'input': 10, 'output': 5, 'reasoning': 0, 'cache': {'read': 90, 'write': 0}}}
        rows.append((f'msg_{i}', 'ses_1', 'assistant', i, ms, ms, json.dumps(data)))
    with closing(sqlite3.connect(root / 'opencode.db')) as db:
        db.executescript(OPENCODE_SCHEMA)
        db.execute("INSERT INTO session_v2 VALUES ('ses_1', 'p', 's', '/d', 'v', 1, 1)")
        db.executemany('INSERT INTO session_message VALUES (?,?,?,?,?,?,?)', rows)
        db.commit()
    return root


def test_opencode_is_detected_and_ingested(env, capsys):
    make_opencode(env / 'opencode')
    a = agents(init(env, capsys, '--json')[1])
    assert (a['opencode']['found'], a['opencode']['calls'], a['opencode']['ingested'], a['opencode']['requests']) == \
        (True, 4, 4, 4)
    assert count(env / 'h', 'opencode') == 4
    assert agents(init(env, capsys, '--json')[1])['opencode']['ingested'] == 0  # idempotent, like the others
    assert 'opencode    found in' in init(env, capsys)[1]
    assert f" --opencode-dir {init_mod._quote(env / 'opencode')} - run again" in init(env, capsys)[1]


def test_opencode_default_dir_comes_from_the_environment(env, capsys, monkeypatch):
    make_opencode(env / 'xdg' / 'opencode')
    monkeypatch.setenv('XDG_DATA_HOME', str(env / 'xdg'))
    assert main(['init', '--home', str(env / 'h'), '--json']) == 0
    a = {e['agent']: e for e in json.loads(capsys.readouterr().out)['agents']}
    assert (a['opencode']['path'], a['opencode']['requests']) == (str(env / 'xdg' / 'opencode'), 4)


def test_first_finding_is_null_on_a_dry_run_and_when_nothing_is_found(env, capsys):
    assert json.loads(init(env, capsys, '--json')[1])['first_finding'] is None
    make_opencode(env / 'opencode')
    assert json.loads(init(env, capsys, '--dry-run', '--json')[1])['first_finding'] is None
    assert 'First thing to look at' not in init(env, capsys, '--dry-run')[1]


def test_no_actionable_finding_says_so_plainly(env, capsys):
    make_opencode(env / 'opencode')  # four tiny calls: no rule has enough to act on
    data = json.loads(init(env, capsys, '--json')[1])
    assert data['first_finding']['id'] is None
    out = init(env, capsys)[1]
    assert init_mod.NO_FINDING in out and 'First thing to look at' not in out


def test_finding_failure_never_fails_init(env, capsys, monkeypatch):
    make_opencode(env / 'opencode')

    def boom(*a, **k):
        raise RuntimeError('SECRETMARKER')

    monkeypatch.setattr(optimise, 'build', boom)
    code, out = init(env, capsys)
    assert code == 0 and 'could not run (RuntimeError)' in out and 'SECRETMARKER' not in out
    assert count(env / 'h', 'opencode') == 4  # the ingest itself still happened


def test_first_finding_is_what_optimise_ranks_first(env, capsys, monkeypatch):
    make_opencode(env / 'opencode')
    fake = {'id': 'R01-abc', 'rule': 'R01', 'status': 'investigate', 'evidence_level': 'observed', 'title': 'Large results',
            'recommendation': {'action': 'Narrow it.'}, 'impact': {'value': 10, 'metric': 'x', 'qualifier': 'observed',
                                                                    'share_of_window_input': 0.5}, 'inspect': ['tokenscope tools']}
    obs = dict(fake, id='R08-x', rule='R08', status='observation')
    seen = {}

    def build(home, **kw):
        seen.update(kw)
        return {'findings': [obs, fake, dict(fake, id='R02-y')]}

    monkeypatch.setattr(optimise, 'build', build)
    f = json.loads(init(env, capsys, '--json')[1])['first_finding']
    assert seen['source'] == 'all'  # every source, as `tokenscope optimise` now defaults to
    assert (f['id'], f['status'], f['share_of_window_input'], f['findings']) == ('R01-abc', 'investigate', 0.5, 3)
    out = init(env, capsys)[1]
    assert 'First thing to look at  [INVESTIGATE]  R01-abc' in out and '(2 more finding(s))' in out
    assert out.index('First thing to look at') < out.index('Next')


def test_malformed_finding_after_build_never_fails_init(env, capsys, monkeypatch):
    make_opencode(env / 'opencode')
    monkeypatch.setattr(optimise, 'build', lambda home, **kw: {'findings': [{'status': 'investigate'}]})
    code, out = init(env, capsys)
    assert code == 0 and 'could not run (KeyError)' in out


def test_unexpected_value_in_rendering_never_fails_init(env, capsys, monkeypatch):
    make_opencode(env / 'opencode')
    bad = {'id': 'R01-x', 'rule': 'R01', 'status': 'investigate', 'evidence_level': 'weird', 'title': 't',
           'recommendation': {'action': 'a'}, 'impact': {}, 'inspect': []}
    monkeypatch.setattr(optimise, 'build', lambda home, **kw: {'findings': [bad]})
    code, out = init(env, capsys)
    assert code == 0 and 'could not run (KeyError)' in out and 'Next' in out
