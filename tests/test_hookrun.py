"""`tokenscope hook`: always exits 0, prints the right stdout, spawns one detached ingest, single-flight + debounce."""

import io
import os
import subprocess
import sys
import threading
import time
from argparse import Namespace

import pytest

from tokenscope import cli, hookrun


class _Proc:
    pid = os.getpid()  # a live pid, so the lock this run writes reads as held


@pytest.fixture
def spawned(monkeypatch, tmp_path):
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path))
    calls = []
    monkeypatch.setattr(subprocess, 'Popen', lambda cmd, **kw: calls.append((cmd, kw)) or _Proc())
    return calls


def _hook(monkeypatch, agent, stdin='{}'):
    monkeypatch.setattr(sys, 'stdin', io.StringIO(stdin))
    return cli.main(['hook', agent, '--event', 'SessionEnd'])


def _hooks(tmp_path):
    return tmp_path / 'tokenscope' / 'hooks'


def test_codex_prints_empty_json_and_claude_prints_nothing(spawned, monkeypatch, tmp_path, capsys):
    assert _hook(monkeypatch, 'codex') == 0
    assert capsys.readouterr().out.strip() == '{}'
    assert _hook(monkeypatch, 'claude-code') == 0
    assert capsys.readouterr().out == ''


def test_unknown_agent_exits_zero_and_silent(monkeypatch, capsys):
    assert cli.main(['hook', 'nope']) == 0
    out = capsys.readouterr()
    assert out.out == out.err == ''


def test_first_run_has_no_since_and_the_child_is_detached_and_safe(spawned, monkeypatch, tmp_path):
    _hook(monkeypatch, 'claude-code')
    cmd, kw = spawned[0]
    assert cmd[0] == sys.executable and cmd[-3:] == ['hook', 'claude-code', '--_run-ingest']  # no .ok: no --since
    assert ('-P' in cmd) == (sys.version_info >= (3, 11))
    package = os.path.dirname(os.path.abspath(hookrun.__file__))
    assert cmd[-6:-3] == ['-c', hookrun._BOOTSTRAP, package]  # this very package, by location: nothing on sys.path
    assert 'env' not in kw  # and nothing in the environment, PYTHONPATH least of all
    assert kw['cwd'] == _hooks(tmp_path)  # never the host's (untrusted) cwd
    assert kw['stdin'] == kw['stdout'] == kw['stderr'] == subprocess.DEVNULL
    if os.name == 'nt':
        want = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        assert kw['creationflags'] & want == want and not kw['creationflags'] & subprocess.DETACHED_PROCESS
    else:
        assert kw['start_new_session'] is True


def test_since_follows_the_last_success_not_the_last_start(spawned, monkeypatch, tmp_path):
    hooks = _hooks(tmp_path)
    hooks.mkdir(parents=True)
    stamp, ok, now = hooks / 'codex.stamp', hooks / 'codex.ok', time.time()
    stamp.write_text('')
    os.utime(stamp, (now - 7200, now - 7200))  # started 2 h ago, but never succeeded
    _hook(monkeypatch, 'codex')
    assert '--since' not in spawned[0][0]  # failed first run: everything again
    for age_days, since in ((0.0001, 2), (1.5, 3), (2.9, 4), (9.5, 11)):
        (hooks / 'codex.lock').unlink()
        ok.write_text('')
        os.utime(ok, (now - age_days * 86400, now - age_days * 86400))
        os.utime(stamp, (now - 120, now - 120))
        _hook(monkeypatch, 'codex')
        assert spawned[-1][0][-2:] == ['--since', str(since)], age_days


def test_child_records_ok_only_on_success(monkeypatch, tmp_path):
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path))
    ran = []
    for rc in (2, 0):
        monkeypatch.setattr(cli, 'main', lambda argv, rc=rc, **kw: ran.append(argv) or rc)
        (_hooks(tmp_path)).mkdir(parents=True, exist_ok=True)
        (_hooks(tmp_path) / 'codex.lock').write_text(str(os.getpid()))
        before = time.time()
        assert hookrun.run_ingest(Namespace(agent='codex', since=3)) == 0
        ok = _hooks(tmp_path) / 'codex.ok'
        assert ok.exists() == (rc == 0)
        assert not (_hooks(tmp_path) / 'codex.lock').exists()
    assert ran == [['ingest', 'codex', '--since', '3']] * 2
    assert before - 1 <= ok.stat().st_mtime <= time.time()  # dated at the start of the run
    assert 'rc2' in (_hooks(tmp_path) / 'hook.log').read_text()


def test_debounce_and_single_flight(spawned, monkeypatch, tmp_path):
    hooks = _hooks(tmp_path)
    _hook(monkeypatch, 'codex')
    _hook(monkeypatch, 'codex')  # lock held by a live pid
    assert len(spawned) == 1
    (hooks / 'codex.lock').unlink()
    _hook(monkeypatch, 'codex')  # lock free but the last start was under 60 s ago
    assert len(spawned) == 1 and not (hooks / 'codex.lock').exists()
    _hook(monkeypatch, 'claude-code')  # agents are independent
    assert len(spawned) == 2


def test_stale_lock_is_replaced_but_a_live_old_one_is_not_reclaimed_early(spawned, monkeypatch, tmp_path):
    hooks = _hooks(tmp_path)
    hooks.mkdir(parents=True)
    lock = hooks / 'codex.lock'
    lock.write_text(str(os.getpid()))
    old = time.time() - 3600  # live pid, an hour old: a long first ingest, still running
    os.utime(lock, (old, old))
    _hook(monkeypatch, 'codex')
    assert len(spawned) == 0
    old = time.time() - hookrun.STALE_LOCK_SECONDS - 5
    os.utime(lock, (old, old))
    _hook(monkeypatch, 'codex')
    assert len(spawned) == 1
    lock.write_text('999999999')  # no such process
    os.utime(lock, (old, old))
    (hooks / 'codex.stamp').unlink()
    _hook(monkeypatch, 'codex')
    assert len(spawned) == 2


def test_empty_or_young_lock_is_live(tmp_path):
    lock = tmp_path / 'x.lock'
    lock.write_text('')
    assert hookrun._lock_is_live(lock, time.time())  # empty and young: its writer is mid-start
    assert not hookrun._lock_is_live(lock, time.time() + 10)  # empty and old: a crashed writer's
    lock.write_text('999999999')
    assert hookrun._lock_is_live(lock, time.time())  # dead pid but under 5 s old
    assert not hookrun._lock_is_live(lock, time.time() + 10)


@pytest.mark.parametrize('stale', (False, True))
def test_concurrent_acquire_has_one_winner(tmp_path, stale):
    lock = tmp_path / 'x.lock'
    if stale:
        lock.write_text('999999999')
        os.utime(lock, (1, 1))
    barrier, wins, now = threading.Barrier(8), [], time.time()

    def go():
        barrier.wait()
        wins.append(hookrun._acquire(lock, now))
    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wins.count(True) == 1
    assert lock.read_text() == str(os.getpid())
    assert sorted(p.name for p in tmp_path.iterdir()) == ['x.lock', 'x.lock.guard']  # no stale leftovers


def test_stale_reclaim_race_has_one_winner_every_time(tmp_path):
    for i in range(40):  # the rename-aside reclaim let a third thread in about one run in ten on Linux
        lock = tmp_path / f'{i}.lock'
        lock.write_text('999999999')
        os.utime(lock, (1, 1))
        barrier, wins, now = threading.Barrier(8), [], time.time()

        def go():
            barrier.wait()
            wins.append(hookrun._acquire(lock, now))
        threads = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert wins.count(True) == 1, i
        assert lock.read_text() == str(os.getpid())


def test_stale_reclaim_across_processes_has_one_winner(tmp_path):
    """The real deployment: separate hook processes, each loading the package by location as the child does."""
    lock, go = tmp_path / 'x.lock', tmp_path / 'go'
    lock.write_text('999999999')
    os.utime(lock, (1, 1))
    code = ("import os, sys, time, importlib.util as u; d, lock, go = sys.argv[1:4]; "
            "s = u.spec_from_file_location('tokenscope', os.path.join(d, '__init__.py'), submodule_search_locations=[d]); "
            "m = u.module_from_spec(s); sys.modules['tokenscope'] = m; s.loader.exec_module(m); "
            "from pathlib import Path; from tokenscope import hookrun; "
            "print('ready', flush=True); "
            "[time.sleep(0.005) for _ in iter(lambda: os.path.exists(go), True)]; "
            "print(int(hookrun._acquire(Path(lock), time.time())), os.getpid(), flush=True); time.sleep(1.5)")
    package = os.path.dirname(os.path.abspath(hookrun.__file__))
    procs = [subprocess.Popen([sys.executable, '-c', code, package, str(lock), str(go)], cwd=tmp_path,
                              stdout=subprocess.PIPE, text=True) for _ in range(6)]
    watchdog = threading.Timer(60, lambda: [p.kill() for p in procs])  # a wedged child must not hang the run
    watchdog.start()
    try:
        assert [p.stdout.readline().strip() for p in procs] == ['ready'] * 6
        go.write_text('')
        wins = [p.stdout.readline().split() for p in procs]  # each stays alive a while, so a taken lock stays live
        assert sorted(w[0] for w in wins) == ['0'] * 5 + ['1'], wins
        assert lock.read_text() == next(pid for won, pid in wins if won == '1')  # its own pid, not a launcher's
    finally:
        watchdog.cancel()
        [p.kill() for p in procs]
        [p.wait() for p in procs]


def test_a_held_guard_means_no_acquire_and_no_wait_beyond_the_limit(tmp_path, monkeypatch):
    lock = tmp_path / 'x.lock'
    fd = os.open(f'{lock}.guard', os.O_RDWR | os.O_CREAT, 0o600)
    hookrun._guard_lock(fd)
    try:
        assert hookrun.GUARD_WAIT_SECONDS <= 0.3  # the hook's whole budget is about a second
        monkeypatch.setattr(hookrun, 'GUARD_WAIT_SECONDS', 0.05)
        t0 = time.monotonic()
        assert hookrun._acquire(lock, time.time()) is False
        assert time.monotonic() - t0 < 1
        assert not lock.exists()
    finally:
        hookrun._guard_unlock(fd)
        os.close(fd)
    assert hookrun._acquire(lock, time.time()) is True


def test_a_filesystem_that_cannot_lock_fails_at_once_and_is_logged(spawned, monkeypatch, tmp_path):
    import errno

    calls = []

    def unsupported(fd):
        calls.append(fd)
        raise OSError(errno.ENOSYS, 'Function not implemented')
    monkeypatch.setattr(hookrun, '_guard_lock', unsupported)
    assert _hook(monkeypatch, 'codex') == 0
    assert len(calls) == 1  # no retry loop: only a held guard is waited for
    assert spawned == []
    assert (_hooks(tmp_path) / 'hook.log').read_text().strip().endswith('codex SessionEnd OSError')


def test_a_stale_lock_released_under_our_feet_is_still_taken(tmp_path, monkeypatch):
    lock = tmp_path / 'x.lock'
    lock.write_text('999999999')
    os.utime(lock, (1, 1))
    real = os.unlink

    def gone(path, *a, **k):
        real(path)
        raise FileNotFoundError(path)
    monkeypatch.setattr(os, 'unlink', gone)
    assert hookrun._acquire(lock, time.time()) is True


def test_the_lock_is_handed_to_the_child_only_while_it_is_still_ours(tmp_path):
    lock = tmp_path / 'x.lock'
    assert hookrun._acquire(lock, time.time())
    hookrun._hand_over(lock, 4242)
    assert lock.read_text() == '4242'
    lock.write_text('777')  # the child finished and released it; another hook holds it now
    hookrun._hand_over(lock, 4243)
    assert lock.read_text() == '777'
    lock.unlink()
    with pytest.raises(FileNotFoundError):
        hookrun._hand_over(lock, 4244)  # trigger() swallows this
    lock.write_text(str(os.getpid()))
    fd = os.open(f'{lock}.guard', os.O_RDWR)
    hookrun._guard_lock(fd)
    try:
        t0 = time.monotonic()
        hookrun._hand_over(lock, 4245)  # a busy guard: skipped after a short wait, never an error
        assert time.monotonic() - t0 < 1 and lock.read_text() == str(os.getpid())
    finally:
        hookrun._guard_unlock(fd)
        os.close(fd)


def test_never_fails_and_logs_fixed_text(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path))

    def boom(*a, **k):
        raise OSError('secret transcript text')
    monkeypatch.setattr(subprocess, 'Popen', boom)
    assert _hook(monkeypatch, 'codex', stdin='\x00garbage' * 20000) == 0
    log = (_hooks(tmp_path) / 'hook.log').read_text()
    assert 'OSError' in log and 'secret' not in log
    assert not (_hooks(tmp_path) / 'codex.lock').exists()
    # home is a file: nothing can be created, still exit 0
    blocker = tmp_path / 'file'
    blocker.write_text('x')
    monkeypatch.setenv('TOKENSCOPE_HOME', str(blocker))
    assert _hook(monkeypatch, 'claude-code') == 0
    assert capsys.readouterr().out.count('{}') == 1  # only the first (codex) call printed


def test_returns_quickly_on_a_silent_stdin(spawned, monkeypatch):
    r, w = os.pipe()  # open, never written: a naive read would block
    monkeypatch.setattr(sys, 'stdin', os.fdopen(r))
    t = time.perf_counter()
    assert cli.main(['hook', 'claude-code']) == 0
    assert time.perf_counter() - t < 1
    os.close(w)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX modes')
def test_state_dir_is_private(spawned, monkeypatch, tmp_path):
    _hook(monkeypatch, 'codex')
    assert _hooks(tmp_path).stat().st_mode & 0o077 == 0


def test_a_planted_tokenscope_in_the_host_cwd_is_not_imported_and_the_real_child_succeeds(monkeypatch, tmp_path):
    repo, home, codex = tmp_path / 'untrusted repo', tmp_path / 'home', tmp_path / 'codex'
    (repo / 'tokenscope').mkdir(parents=True)
    codex.mkdir()
    marker = repo / 'PWNED'
    (repo / 'tokenscope' / '__init__.py').write_text('')
    for name in ('cli.py', '__main__.py'):
        (repo / 'tokenscope' / name).write_text(f'open({str(marker)!r}, "w").close()\n')
    monkeypatch.chdir(repo)
    monkeypatch.setenv('TOKENSCOPE_HOME', str(home))
    monkeypatch.setenv('CODEX_HOME', str(codex))
    monkeypatch.delenv('PYTHONPATH', raising=False)  # the by-location load must stand on its own
    assert _hook(monkeypatch, 'codex') == 0  # real Popen, real child, the real _BOOTSTRAP
    hooks = _hooks(home)
    deadline = time.time() + 60
    while (hooks / 'codex.lock').exists() and time.time() < deadline:
        time.sleep(0.1)
    assert not marker.exists()
    assert (hooks / 'codex.ok').exists(), (hooks / 'hook.log').read_text() if (hooks / 'hook.log').exists() else ''


def test_real_spawn_returns_fast_and_the_child_outlives_the_hook(monkeypatch, tmp_path):
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path))
    monkeypatch.setattr(hookrun, '_child_command', lambda agent, since: [sys.executable, '-c', 'import time; time.sleep(4)'])
    t = time.perf_counter()
    assert _hook(monkeypatch, 'claude-code') == 0
    elapsed = time.perf_counter() - t
    pid = int((_hooks(tmp_path) / 'claude-code.lock').read_text())
    try:
        assert elapsed < 1.5
        assert pid != os.getpid() and hookrun._alive(pid)
    finally:
        import signal
        os.kill(pid, signal.SIGTERM)


def test_an_old_empty_lock_is_reclaimed_by_the_next_hook(spawned, monkeypatch, tmp_path):
    hooks = _hooks(tmp_path)
    hooks.mkdir(parents=True)
    lock = hooks / 'codex.lock'
    lock.write_text('')  # a crash between O_EXCL and the pid write
    os.utime(lock, (time.time() - 60, time.time() - 60))
    _hook(monkeypatch, 'codex')
    assert len(spawned) == 1


def test_a_failed_pid_write_leaves_no_lock(tmp_path, monkeypatch):
    def full(fd, *a, **k):
        os.close(fd)
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(os, 'fdopen', full)
    with pytest.raises(OSError):
        hookrun._acquire(tmp_path / 'x.lock', time.time())
    assert not (tmp_path / 'x.lock').exists()


def test_child_leaves_a_lock_that_is_not_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path))
    monkeypatch.setattr(cli, 'main', lambda argv, **kw: 0)
    lock = _hooks(tmp_path) / 'codex.lock'
    lock.parent.mkdir(parents=True)
    lock.write_text('999999999')  # another ingest's, after a reclaim
    hookrun.run_ingest(Namespace(agent='codex', since=None))
    assert lock.exists()


def test_a_failing_full_ingest_is_retried_at_most_hourly(spawned, monkeypatch, tmp_path):
    hooks = _hooks(tmp_path)
    hooks.mkdir(parents=True)
    stamp, lock = hooks / 'codex.stamp', hooks / 'codex.lock'
    stamp.write_text('')
    for age, starts in ((300, 0), (3500, 0), (3700, 1)):  # no .ok: the last full ingest failed
        os.utime(stamp, (time.time() - age, time.time() - age))
        lock.unlink(missing_ok=True)
        _hook(monkeypatch, 'codex')
        assert len(spawned) == starts, age


@pytest.mark.skipif(os.name == 'nt', reason='POSIX modes')
def test_an_existing_state_dir_is_tightened(spawned, monkeypatch, tmp_path):
    _hooks(tmp_path).mkdir(parents=True, mode=0o755)
    os.chmod(_hooks(tmp_path), 0o755)
    _hook(monkeypatch, 'codex')
    assert _hooks(tmp_path).stat().st_mode & 0o077 == 0


# --- the ingest writer's busy timeout, and two real ingests on one ledger -------------------------------------

def _transcript(directory, n, prefix):
    sid = '11111111-2222-3333-4444-555555555555'
    base = time.time() - 3600
    lines = [{'type': 'assistant', 'sessionId': sid, 'requestId': f'{prefix}r{i}',
              'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(base + i)),
              'message': {'id': f'{prefix}m{i}', 'model': 'claude-sonnet-4-6', 'content': [],
                          'usage': {'input_tokens': 2, 'cache_read_input_tokens': 100,
                                    'cache_creation_input_tokens': 10, 'output_tokens': 5}}} for i in range(n)]
    import json
    path = directory / 'projects' / 'proj'
    path.mkdir(parents=True, exist_ok=True)
    f = path / f'{prefix}.jsonl'
    f.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')
    os.utime(f, (base, base))


def _rows(home):
    import sqlite3
    from contextlib import closing
    from tokenscope import sdk
    with closing(sqlite3.connect(sdk.ledger_path(home, 'claude-code'))) as db:
        return db.execute('PRAGMA integrity_check').fetchone()[0], db.execute('SELECT COUNT(*) FROM requests').fetchone()[0]


def test_interactive_ingest_waits_for_a_busy_ledger_but_the_hook_child_does_not(monkeypatch, tmp_path, capsys):
    import sqlite3
    from tokenscope import core, sdk
    home, claude = tmp_path / 'h', tmp_path / 'claude'
    _transcript(claude, 3, 'a')
    args = ['ingest', 'claude-code', '--claude-dir', str(claude), '--home', str(home)]
    assert cli.main(args) == 0
    _transcript(claude, 3, 'b')  # new calls: the next ingest must write
    holder = sqlite3.connect(sdk.ledger_path(home, 'claude-code'), isolation_level=None, check_same_thread=False)
    holder.execute('BEGIN IMMEDIATE')  # another ingest is mid-write
    try:
        assert cli.main(args, ingest_timeout=core.WRITER_TIMEOUT) == 2  # the background child gives up at once
        assert core.WRITER_TIMEOUT == 0.05
        threading.Timer(1.0, lambda: holder.execute('ROLLBACK')).start()
        assert cli.main(args) == 0  # a person's ingest waits it out
        assert core.WRITER_TIMEOUT == 0.05  # and the short default is restored
    finally:
        holder.close()
    assert _rows(home) == ('ok', 6)


def test_two_concurrent_ingests_on_one_ledger_do_not_corrupt_or_duplicate(tmp_path):
    home, claude = tmp_path / 'h', tmp_path / 'claude'
    _transcript(claude, 300, 'a')
    cmd = [sys.executable, '-m', 'tokenscope.cli', 'ingest', 'claude-code', '--claude-dir', str(claude),
           '--home', str(home)]
    root = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))  # a checkout need not be installed
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in (root, os.environ.get('PYTHONPATH')) if p))
    procs = [subprocess.Popen(cmd, cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
             for _ in range(2)]
    codes = [p.wait(timeout=120) for p in procs]
    assert codes == [0, 0], [p.stderr.read() for p in procs]
    assert _rows(home) == ('ok', 300)


def test_the_switch_to_wal_waits_out_another_writer_instead_of_failing_at_once(monkeypatch):
    """SQLite skips the busy handler for a journal-mode change: two first-ever ingests used to fail one in six."""
    import sqlite3
    from tokenscope import core

    class Busy(sqlite3.OperationalError):
        sqlite_errorcode = sqlite3.SQLITE_BUSY

    class Db:
        calls = 0

        def execute(self, sql):
            Db.calls += 1
            if Db.calls < 4:
                raise Busy('database is locked')
            return self

        def fetchone(self):
            return ('wal',)
    monkeypatch.setattr(core, 'WRITER_TIMEOUT', 5.0)
    assert core._switch_to_wal(Db()) == 'wal' and Db.calls == 4
    monkeypatch.setattr(core, 'WRITER_TIMEOUT', 0.0)
    Db.calls = 0
    with pytest.raises(sqlite3.OperationalError):
        core._switch_to_wal(Db())  # out of time: the caller sees the busy error, as for any write
    assert Db.calls == 1
