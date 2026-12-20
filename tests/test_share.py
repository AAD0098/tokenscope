"""`tokenscope share`: allowlisted, so planted names never reach the output (docs/validate.md)."""

import json
import os
import time

import pytest

from tokenscope import optimise, share
from tokenscope.cli import main

T0 = time.time() - 86400


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))


def make_claude(root):
    """One Claude Code session with repeated large tool output. Every name-bearing field carries a SECRET marker."""
    sid = 'SECRETSID-0000-4000-8000-000000000001'
    d = root / 'projects' / 'C--SECRETPROJ'
    d.mkdir(parents=True)
    lines, ctx, t, n = [], 8_000, T0, 0

    def call(content, grow):
        nonlocal ctx, t, n
        n, t = n + 1, t + 20
        lines.append({'type': 'assistant', 'sessionId': sid, 'timestamp': iso(t), 'requestId': f'req_{n}', 'cwd': '/SECRETDIR',
                      'message': {'id': f'msg_{n}', 'model': 'SECRETMODEL', 'content': content,
                                  'usage': {'input_tokens': 3, 'cache_read_input_tokens': ctx,
                                            'cache_creation_input_tokens': grow, 'output_tokens': 400}}})
        ctx += grow

    for i in range(4):
        call([{'type': 'tool_use', 'id': f'u{i}', 'name': 'mcp__SECRETSRV__fetch', 'input': {'url': 'https://SECRETURL'}}], 600)
        lines.append({'type': 'user', 'sessionId': sid, 'timestamp': iso(t + 5), 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': f'u{i}', 'content': 'SECRETTEXT ' * 10_000}]}})
        call([{'type': 'text', 'text': 'SECRETREPLY'}], 26_000)
    for i in range(12):
        call([{'type': 'tool_use', 'id': f'r{i}', 'name': 'Read', 'input': {'file_path': '/SECRETFILE.py'}}], 500)
        lines.append({'type': 'user', 'sessionId': sid, 'timestamp': iso(t + 5), 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': f'r{i}', 'content': 'x = 1\n' * 2_000}]}})
    for _ in range(20):
        call([{'type': 'text', 'text': 'SECRETREPLY'}], 300)
    f = d / f'{sid}.jsonl'
    f.write_text('\n'.join(json.dumps(x) for x in lines) + '\n', encoding='utf-8')
    os.utime(f, (T0, T0))
    return root / 'projects'


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(k, str(tmp_path / 'userhome'))
    for k in ('CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'HERMES_HOME', 'TOKENSCOPE_HOME', 'OPENCODE_DATA_DIR', 'XDG_DATA_HOME'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'localappdata'))
    return tmp_path


def run_share(env, capsys, claude):
    home = env / 'SECRETHOME'
    assert main(['ingest', 'claude-code', '--home', str(home), '--claude-dir', str(claude)]) == 0
    capsys.readouterr()
    assert main(['share', '--home', str(home), '--claude-dir', str(claude)]) == 0
    return capsys.readouterr().out


def test_planted_names_never_appear_and_findings_still_do(env, capsys):
    out = run_share(env, capsys, make_claude(env / 'claude'))
    assert 'SECRET' not in out and str(env) not in out and env.as_posix() not in out
    data = json.loads(out)
    assert data['schema'] == share.SCHEMA and data['optimise']['error'] is None
    rules = {f['rule'] for f in data['optimise']['findings']}
    assert {'R01', 'R02'} <= rules  # the test is not vacuous: the planted waste is found and summarised
    assert data['ledger_rows']['claude-code'] == 40 and data['ledger_rows']['codex'] == 0
    assert data['optimise']['capabilities']['claude-code']['tool_attribution'] == 'available'
    assert data['optimise']['coverage']['tool_result_input_tokens'] > 0


def test_only_allowlisted_keys(env, capsys):
    data = json.loads(run_share(env, capsys, make_claude(env / 'claude')))
    assert set(data) == {'schema', 'note', 'tokenscope', 'python', 'os', 'generated_on', 'ledger_rows', 'optimise'}
    assert set(data['optimise']) == {'error', 'seconds', 'window_days', 'coverage', 'outcomes', 'capabilities',
                                     'findings', 'rule_errors'}
    assert set(data['optimise']['coverage']) == set(share.COVERAGE)
    for f in data['optimise']['findings']:
        assert set(f) == {'rule', 'status', 'evidence_level', 'share_of_window_input', 'impact_qualifier'}


def test_free_text_in_a_finding_or_capability_is_dropped(env, capsys, monkeypatch):
    def build(home, **kw):
        f = {'rule': 'R01', 'status': 'investigate', 'evidence_level': 'observed', 'id': 'R01-SECRET',
             'title': 'SECRET', 'impact': {'share_of_window_input': 0.3, 'qualifier': 'SECRETQ'}}
        bad = {'rule': 'R01 SECRET', 'status': 'SECRET', 'evidence_level': 'SECRET', 'impact': {}}
        return {'window_days': 7, 'coverage': {'calls': 'SECRET', 'outcomes': {'tasks': 1}}, 'findings': [f, bad],
                'capabilities': {'claude-code': {'token_usage': 'available', 'x': 'SECRETCAP', '/SECRETKEY': 'available'},
                                 'SECRETSRC': {}}}

    monkeypatch.setattr(optimise, 'build', build)
    out = json.dumps(share.build(env / 'h'))
    assert 'SECRET' not in out
    d = json.loads(out)['optimise']
    assert d['coverage']['calls'] is None and d['findings'][0]['impact_qualifier'] is None
    assert d['findings'][0]['rule'] == 'R01' and d['findings'][1]['rule'] is None
    assert d['findings'][1]['status'] is None and d['findings'][1]['evidence_level'] is None
    assert d['capabilities'] == {'claude-code': {'token_usage': 'available'}}


def test_a_failed_analysis_is_reported_not_raised(env, capsys, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('SECRET')

    monkeypatch.setattr(optimise, 'build', boom)
    assert main(['share', '--home', str(env / 'h')]) == 0
    out = capsys.readouterr().out
    assert 'SECRET' not in out and json.loads(out)['optimise']['error'] == 'RuntimeError'


def test_share_writes_nothing(env, capsys):
    claude = make_claude(env / 'claude')
    home = env / 'h'
    assert main(['ingest', 'claude-code', '--home', str(home), '--claude-dir', str(claude)]) == 0
    # files only: a read-only WAL reader creates and removes -shm beside the ledger, which moves the directory mtime
    files = lambda: {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in env.rglob('*')  # noqa: E731
                     if p.is_file() and not p.name.endswith(('-shm', '-wal'))}
    before = files()
    assert main(['share', '--home', str(home), '--claude-dir', str(claude)]) == 0
    assert files() == before


def test_odd_exception_class_name_is_not_copied(env, monkeypatch):
    Weird = type('/home/SECRET user', (RuntimeError,), {})

    def boom(*a, **k):
        raise Weird()

    monkeypatch.setattr(optimise, 'build', boom)
    out = share.build(env / 'h')
    assert out['optimise']['error'] == 'RuntimeError' and 'SECRET' not in json.dumps(out)  # base name only


def test_custom_exception_names_and_local_versions_are_not_copied(env, monkeypatch):
    class AliceSmith(Exception):
        __module__ = 'builtins'  # claiming a trusted module must not help

    def boom(*a, **k):
        raise AliceSmith()

    monkeypatch.setattr(optimise, 'build', boom)
    monkeypatch.setattr('tokenscope.cli._version', lambda: '1.0.0+AliceSmith')
    out = share.build(env / 'h')
    assert (out['optimise']['error'], out['tokenscope']) == ('Exception', 'unknown')
    assert 'Alice' not in json.dumps(out)
    monkeypatch.setattr('tokenscope.cli._version', lambda: '0.10.0')
    assert share.build(env / 'h')['tokenscope'] == '0.10.0'
