import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from tokenscope.cli import main


def digest(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(root).rglob('*')) if p.is_file()}


def rows(root):
    with sqlite3.connect(Path(root) / 'tokenscope' / 'ledger.sqlite3') as db:
        return db.execute('SELECT session_id, model, started_at, input_tokens, cache_write_tokens FROM requests ORDER BY event_id').fetchall()


def demo(out, *extra):
    return main(['demo', '--out', str(out), '--anchor', 'fixed', *extra])


def test_deterministic_same_seed(tmp_path):
    assert demo(tmp_path / 'a') == 0 and demo(tmp_path / 'b') == 0
    assert rows(tmp_path / 'a') == rows(tmp_path / 'b') and len(rows(tmp_path / 'a')) > 50
    assert digest(tmp_path / 'a') == digest(tmp_path / 'b')  # ledgers, state.db, outcomes, README: every byte
    assert demo(tmp_path / 'c', '--seed', '8') == 0 and rows(tmp_path / 'c') != rows(tmp_path / 'a')
    assert sorted(digest(tmp_path / 'a')) == sorted(digest(tmp_path / 'c'))
    assert all(r[0].startswith('demo_') and r[1] in ('demo-large', 'demo-medium', 'demo-small') for r in rows(tmp_path / 'a'))


def test_content_shape(tmp_path):
    demo(tmp_path)
    files = set(digest(tmp_path))
    assert {'README.txt', 'state.db', 'tokenscope/ledger.sqlite3', 'tokenscope/outcomes.jsonl',
            'profiles/coder/state.db', 'profiles/reviewer/tokenscope/ledger.sqlite3'} <= files
    assert 'synthetic' in (tmp_path / 'README.txt').read_text(encoding='utf-8').lower()
    every = [x for p in ('', 'profiles/coder', 'profiles/reviewer') for x in rows(tmp_path / p)]
    assert sum(x[3] is None for x in every) == 3  # unknown-usage rows are NULL, not 0
    peak = max(x[3] or 0 for x in every)
    assert 120_000 < peak <= 155_000
    tasks = [json.loads(x) for x in (tmp_path / 'tokenscope' / 'outcomes.jsonl').read_text(encoding='utf-8').splitlines()]
    assert any(t['passed'] for t in tasks) and not all(t['passed'] for t in tasks)


def test_refuses_non_empty_dir(tmp_path, capsys):
    out = tmp_path / 'home'
    out.mkdir()
    (out / 'precious.txt').write_text('keep', encoding='utf-8')
    assert demo(out) == 2 and 'not empty' in capsys.readouterr().err
    assert demo(out, '--force') == 2  # --force only replaces a previous demo, never foreign data
    assert (out / 'precious.txt').read_text(encoding='utf-8') == 'keep' and not (out / 'README.txt').exists()
    assert not (tmp_path / 'tokenscope').exists()


def test_force_replaces_previous_demo(tmp_path):
    demo(tmp_path / 'd')
    before = digest(tmp_path / 'd')
    assert demo(tmp_path / 'd') == 2
    assert demo(tmp_path / 'd', '--force', '--seed', '9') == 0 and digest(tmp_path / 'd') != before


def test_end_to_end_profile_and_other_commands(tmp_path, capsys):
    out = tmp_path / 'demo'
    assert main(['demo', '--out', str(out)]) == 0  # default anchor: data ends now, so default windows show it
    capsys.readouterr()
    assert main(['profile', '--home', str(out), '--json']) == 0
    d = json.loads(capsys.readouterr().out)
    assert d['schema'] == 'tokenscope.profile.v1'
    kinds = {f['kind'] for f in d['waste']['findings']}
    assert {'repeated_file_reads', 'idle_gap_cache_rebuilds'} <= kinds
    assert any(t['tool'].startswith('mcp:') for t in d['consumers']['tools'])
    assert d['inefficient_sessions'] and set(d['profiles']) == {'default', 'coder', 'reviewer'}
    assert d['usage']['unknown_usage_calls'] == 3 and d['usage']['cache_read_share_of_input_pct'] > 85
    o = d['outcomes']
    assert o['available'] and o['weighted_per_success'] > 0 and o['joined'] >= 5
    sid = d['inefficient_sessions'][0]['session']
    assert main(['profile', '--home', str(out), '--session', sid, '--json']) == 0
    s = json.loads(capsys.readouterr().out)
    assert s['mode'] == 'session' and len(s['timeline']) == s['totals']['calls'] and s['waste']['findings']
    assert main(['profile', '--home', str(out)]) == 0
    assert len(capsys.readouterr().out.splitlines()) <= 45
    for cmd in ('today', 'week', 'tools', 'waste', 'sessions', 'models', 'projects'):
        assert main([cmd, '--home', str(out)]) == 0
    capsys.readouterr()
    assert main(['report', '--home', str(out), '--out', str(tmp_path / 'r.html')]) == 0
    assert (tmp_path / 'r.html').stat().st_size > 1000


def link(target, at):
    try:
        os.symlink(target, at, target_is_directory=Path(target).is_dir())
    except (OSError, NotImplementedError):
        pytest.skip('this OS/account cannot create symlinks')


def outside(tmp_path):
    """A stand-in for a real Hermes profile: files a demo must never touch."""
    d = tmp_path / 'real'
    (d / 'tokenscope').mkdir(parents=True)
    (d / 'state.db').write_bytes(b'precious state')
    (d / 'tokenscope' / 'ledger.sqlite3').write_bytes(b'precious ledger')
    (d / 'tokenscope' / 'outcomes.jsonl').write_bytes(b'precious outcomes')
    return d


def test_force_refuses_symlinked_profile_dir(tmp_path, capsys):  # review #1
    out, real = tmp_path / 'd', outside(tmp_path)
    demo(out)
    shutil.rmtree(out / 'profiles' / 'coder')
    link(real, out / 'profiles' / 'coder')
    before = digest(real)
    assert demo(out, '--force') == 2 and 'link' in capsys.readouterr().err
    assert digest(real) == before


def test_force_refuses_symlinked_tokenscope_dir_and_file(tmp_path):  # review #1
    out, real = tmp_path / 'd', outside(tmp_path)
    demo(out)
    shutil.rmtree(out / 'tokenscope')
    link(real / 'tokenscope', out / 'tokenscope')
    before = digest(real)
    assert demo(out, '--force') == 2 and digest(real) == before
    (out / 'tokenscope').unlink()
    (out / 'tokenscope').mkdir()
    (out / 'state.db').unlink()
    link(real / 'state.db', out / 'state.db')
    assert demo(out, '--force') == 2 and digest(real) == before


@pytest.mark.skipif(os.name != 'nt', reason='Windows junctions')
def test_force_refuses_junctioned_profile_dir(tmp_path):  # review re-check: junctions need no privilege
    import _winapi

    out, real = tmp_path / 'd', outside(tmp_path)
    demo(out)
    shutil.rmtree(out / 'profiles' / 'coder')
    _winapi.CreateJunction(str(real), str(out / 'profiles' / 'coder'))
    before = digest(real)
    assert demo(out, '--force') == 2 and digest(real) == before


def test_refuses_out_that_is_a_symlink(tmp_path, capsys):  # review #1
    real = outside(tmp_path)
    link(real, tmp_path / 'ln')
    before = digest(real)
    assert demo(tmp_path / 'ln', '--force') == 2 and 'symlink' in capsys.readouterr().err
    assert digest(real) == before


def test_force_refuses_foreign_ledger_behind_copied_readme(tmp_path, capsys):  # review #1 residual risk
    out = tmp_path / 'd'
    demo(out)
    ledger = out / 'tokenscope' / 'ledger.sqlite3'
    with sqlite3.connect(ledger) as db:
        db.execute("UPDATE requests SET session_id = 'real-session' WHERE rowid = 1")
    db.close()
    before = digest(out)
    assert demo(out, '--force') == 2 and 'not a demo ledger' in capsys.readouterr().err
    assert digest(out) == before


def test_force_keeps_foreign_files_and_dirs(tmp_path):  # never rmtree
    out = tmp_path / 'd'
    demo(out)
    (out / 'notes').mkdir()
    (out / 'notes' / 'mine.txt').write_text('keep', encoding='utf-8')
    assert demo(out, '--force') == 0 and (out / 'notes' / 'mine.txt').read_text(encoding='utf-8') == 'keep'


def test_readme_reproduction_command(tmp_path):  # review #11
    demo(tmp_path / 'a')
    assert '--anchor fixed' in (tmp_path / 'a' / 'README.txt').read_text(encoding='utf-8')
    assert main(['demo', '--out', str(tmp_path / 'b'), '--now', '1700000000']) == 0
    text = (tmp_path / 'b' / 'README.txt').read_text(encoding='utf-8')
    assert '--now 1700000000' in text and '--anchor' not in text.split('Try:')[0]
