import json
import sqlite3
from contextlib import closing
import subprocess
import time

import pytest

from tokenscope import alert
from tokenscope.cli import main
from tokenscope.core import SCHEMA
from tokenscope.sources import sid8

SID = 'private-session-id-123'
T0 = 1_000_000.0


@pytest.fixture
def env(tmp_path):
    home = tmp_path / 'hermes'
    data = home / 'tokenscope'
    data.mkdir(parents=True)
    db = data / 'ledger.sqlite3'
    with closing(sqlite3.connect(db)) as c:
        c.executescript(SCHEMA)
    work = tmp_path / 'work'
    work.mkdir()
    clock = [T0]

    def add(tokens, ts, sid=SID, kind='main', outcome='success'):
        with closing(sqlite3.connect(db)) as c, c:
            c.execute('INSERT INTO requests (event_id, request_id, kind, outcome, session_id, started_at, ended_at,'
                      ' input_tokens) VALUES (?,?,?,?,?,?,?,?)', (f'{tokens}{ts}{sid}{kind}', 'r', kind, outcome, sid, ts, ts, tokens))
    hook = alert.make_hook(home, data, db, clock=lambda: clock[0])
    return dict(home=home, data=data, hook=hook, add=add, clock=clock, work=work, db=db)


def call(e, **kw):
    p = dict(session_id=SID, platform='cli', parent_session_id='', user_message='SECRET PROMPT')
    return e['hook'](**{**p, **kw})


def test_thresholds_once_only_and_rearm(env, monkeypatch):
    monkeypatch.setattr(alert, '_cwd', lambda: str(env['work']))
    (env['data'] / alert.SETTINGS).write_text('{"auto_file": true}', encoding='utf-8')  # the safety-net file is opt-in
    env['add'](100_000, T0)
    assert call(env) is None
    env['add'](121_000, T0)
    r = call(env)
    assert '121K / 160K' in r['context'] and '.hermes-handoff/LATEST.md' in r['context']
    assert len(r['context'].split()) <= 60
    assert call(env) is None
    env['add'](151_000, T0 + 1)
    assert 'very expensive' in call(env)['context']
    for _ in range(100):  # safety net is written by a background thread at 'now'
        if list(env['work'].glob('.hermes-handoff/auto-*.md')):
            break
        time.sleep(0.05)
    assert list(env['work'].glob('.hermes-handoff/auto-*.md'))
    assert call(env) is None
    env['add'](30_000, T0 + 2)  # compression
    call(env)
    env['add'](125_000, T0 + 3)
    assert call(env) is not None


def test_skips_children_cron_aux_other_profile_and_disabled(env):
    env['add'](155_000, T0)
    assert call(env, parent_session_id='parent') is None
    assert call(env, platform='cron') is None
    assert call(env, session_id='other') is None
    hook = alert.make_hook(env['home'].parent / 'profiles' / 'coder', env['data'], env['db'], clock=lambda: T0)
    assert hook(session_id=SID, platform='cli') is None
    (env['data'] / alert.SETTINGS).write_text('{"enabled": false}')
    assert call(env) is None
    # aux and failed rows never count
    env['add'](190_000, T0 + 5, sid='s2', kind='auxiliary')
    assert call(env, session_id='s2') is None


def test_idle_gap_warns_once_at_60k(env):
    env['add'](70_000, T0 - 7200)
    assert 'idle' in call(env)['context']
    assert call(env) is None
    env['add'](70_000, T0 - 100)  # active again: gap <= idle_s re-arms the idle warning
    assert call(env) is None
    state = json.loads((env['data'] / alert.STATE).read_text())
    assert list(state) == [sid8(SID)] and state[sid8(SID)]['idle'] == 0
    env['clock'][0] = T0 + 7200  # a second idle spell warns again, once
    assert 'idle' in call(env)['context']
    assert call(env) is None


def test_failed_ledger_rows_never_count(env):
    env['add'](190_000, T0, outcome='error')
    env['add'](190_000, T0 + 1, outcome='failed')
    assert call(env) is None
    env['add'](70_000, T0 - 7200, sid='s3', outcome='error')
    assert call(env, session_id='s3') is None


@pytest.mark.parametrize('kind', ['soon', 'now', 'idle'])
def test_messages_stay_within_60_words(kind):
    for auto in (None, True):
        assert len(alert.message(kind, 190_000, '/some/work/folder', auto).split()) <= 60


def test_idle_gap_below_floor_silent(env):
    env['add'](50_000, T0 - 7200)
    assert call(env) is None


def test_custom_threshold_from_settings(env):
    (env['data'] / alert.SETTINGS).write_text('{"soon": 50000, "now": 60000}')
    env['add'](55_000, T0)
    assert 'getting expensive' in call(env)['context']


def test_corrupt_state_and_settings_fail_soft(env, monkeypatch):
    monkeypatch.setattr(alert, '_cwd', lambda: str(env['work']))
    (env['data'] / alert.STATE).write_text('{not json')
    (env['data'] / alert.SETTINGS).write_text('][')
    env['add'](125_000, T0)
    assert call(env) is not None
    env['db'].unlink()
    assert call(env) is None
    assert call(env, session_id=None) is None


def test_no_raw_ids_or_prompt_in_state_or_note(env, monkeypatch):
    monkeypatch.setattr(alert, '_cwd', lambda: str(env['work']))
    env['add'](155_000, T0)
    note = call(env)['context']
    time.sleep(1)  # background handoff write
    blob = (env['data'] / alert.STATE).read_text() + note + ''.join(
        p.read_text() for p in env['work'].glob('.hermes-handoff/*.md'))
    assert SID not in blob and 'SECRET' not in blob and sid8(SID) in blob


def test_handoff_helper_in_temp_git_repo(tmp_path, capsys):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git = lambda *a: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *a], cwd=repo, check=True,
                                    capture_output=True)
    git('init', '-q')
    (repo / 'a.txt').write_text('x')
    git('add', '.')
    git('commit', '-qm', 'first subject')
    (repo / 'a.txt').write_text('y')
    assert main(['handoff', '--cwd', str(repo)]) == 0
    out, = (repo / '.hermes-handoff').glob('auto-*.md')
    text = out.read_text()
    assert 'first subject' not in text and 'a.txt' in text and ' @ ' in text and 'never executes git' in text
    assert (repo / '.git' / 'info' / 'exclude').read_text().count('.hermes-handoff') == 1
    main(['handoff', '--cwd', str(repo)])
    assert (repo / '.git' / 'info' / 'exclude').read_text().count('.hermes-handoff') == 1
    assert '.hermes-handoff' not in subprocess.run(['git', 'status', '--porcelain'], cwd=repo, capture_output=True, text=True).stdout


def test_handoff_non_git_and_missing_dir(tmp_path):
    assert main(['handoff', '--cwd', str(tmp_path)]) == 0
    assert 'not a readable repository' in next((tmp_path / '.hermes-handoff').glob('auto-*.md')).read_text()
    assert main(['handoff', '--cwd', str(tmp_path / 'nope')]) == 1


def test_concurrent_updates_for_different_chats_both_survive(env, monkeypatch):
    """Chat A reads the state, then chat B updates and finishes while A is still holding its stale copy."""
    import threading
    sid_b = 'other-session-id-456'
    env['add'](125_000, T0)
    env['add'](125_000, T0, sid=sid_b)
    monkeypatch.setattr(alert, 'LOCK_WAIT', 10.0)  # B must outwait A's pause below, however slow the runner
    b_done, a_loaded, real_load = threading.Event(), threading.Event(), alert._load

    def slow_first_load(path):
        data = real_load(path)
        if not a_loaded.is_set():  # only chat A (the first reader) pauses between read and write
            a_loaded.set()
            b_done.wait(0.5)  # with the lock, B is blocked until A saves, so this always times out by design
        return data
    monkeypatch.setattr(alert, '_load', slow_first_load)

    def chat_b():
        a_loaded.wait(5)
        call(env, session_id=sid_b)
        b_done.set()
    t = threading.Thread(target=chat_b)
    t.start()
    call(env)
    t.join(10)
    assert not t.is_alive()
    assert set(json.loads((env['data'] / alert.STATE).read_text())) == {sid8(SID), sid8(sid_b)}


def test_held_lock_falls_back_to_best_effort_write_within_lock_wait(env, monkeypatch):
    import os
    from tokenscope.outcomes import _try_lock
    monkeypatch.setattr(alert, 'LOCK_WAIT', 0.05)
    env['add'](125_000, T0)
    fd = os.open(str(env['data'] / alert.STATE) + '.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0))
    try:
        _try_lock(fd)  # another holder (here another handle) keeps the lock
        start = time.monotonic()
        assert 'getting expensive' in call(env)['context']
        assert time.monotonic() - start < 2
    finally:
        os.close(fd)
    assert json.loads((env['data'] / alert.STATE).read_text())[sid8(SID)]['level'] == 1
