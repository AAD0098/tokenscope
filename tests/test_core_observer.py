import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

from tokenscope.cli import main
from tokenscope import observer as observer_module
from tokenscope.core import bind_task, inspect_task, reader, record, summary
from tokenscope.observer import Observer


def test_explicit_binding_and_turnless_auxiliary_remain_distinct(tmp_path, capsys):
    db = tmp_path / 'ledger.sqlite3'
    cli = ['--db', str(db)]
    assert main([*cli, 'status']) == 0
    assert json.loads(capsys.readouterr().out)['ledger'] == 'not_initialized'
    assert not db.exists()
    payload = {'api_request_id': 'aux-request', 'aux_task': 'title', 'started_at': 1.0,
               'retry_count': 0, 'error': 'PRIVATE error body', 'error_type': 'RuntimeError'}
    assert record(db, 'post_auxiliary_call', payload)
    assert not record(db, 'post_auxiliary_call', payload)
    assert record(db, 'post_auxiliary_call', {**payload, 'started_at': 2.0, 'retry_count': 1,
                                             'error': None, 'task_id': 'hermes-id',
                                             'usage': {'prompt_tokens': 0, 'output_tokens': 0}})
    bind_task(db, 'hermes-id', 'migration')
    assert main([*cli, 'stats']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['coverage']['attribution'] == {'explicit': 1, 'inferred': 0, 'unallocated': 1}
    assert data['coverage']['with_usage'] == data['coverage']['without_usage'] == 1
    assert main([*cli, 'task', 'inspect', 'migration']) == 0
    assert json.loads(capsys.readouterr().out)['requests'][0]['task_id'] == 'migration'
    assert main([*cli, 'task', 'export', '--unallocated']) == 0
    exported = capsys.readouterr().out
    assert 'PRIVATE' not in exported
    assert json.loads(exported)[0]['outcome'] == 'failed'
    assert main([*cli, 'doctor']) == 0
    assert json.loads(capsys.readouterr().out)['integrity'] == 'ok'


def test_observer_drops_overflow_and_drains_cleanly(tmp_path, monkeypatch):
    db = tmp_path / 'ledger.sqlite3'
    release = threading.Event()
    entered = threading.Event()

    class PausedObserver(Observer):
        def _write(self, row):
            entered.set()
            assert release.wait(5)
            super()._write(row)

    monkeypatch.setenv('TOKENSCOPE_QUEUE_CAPACITY', '1')
    observer = PausedObserver(db)
    try:
        enqueue = observer.callback('post_api_request')
        assert enqueue(api_request_id='one', response={'content': 'PRIVATE'}) is None
        assert entered.wait(5)
        enqueue(api_request_id='two', request={'authorization': 'PRIVATE'})
        enqueue(api_request_id='three')
        enqueue()
    finally:
        release.set()
        assert observer.close()
    assert summary(db)['requests'] == 2
    assert 'PRIVATE' not in json.dumps(inspect_task(db, None))
    health = _health(db)
    assert health['dropped'] == health['invalid'] == 1


def test_storage_failure_is_fail_open_and_recovers(tmp_path, caplog):
    db = tmp_path / 'blocked' / 'ledger.sqlite3'
    db.parent.write_text('PRIVATE')
    observer = Observer(db)
    try:
        enqueue = observer.callback('post_api_request')
        enqueue(api_request_id='lost')
        _drained(observer)
        db.parent.unlink()
        enqueue(api_request_id='saved')
    finally:
        assert observer.close()
    assert summary(db)['requests'] == 1
    assert 'PRIVATE' not in caplog.text
    health = _health(db)
    assert health['permanent'] == health['dropped'] == 1
    assert health['write_errors'] >= 1
    assert 'retried' not in health


def _health(path):
    with reader(path) as db:
        assert db is not None
        return dict(db.execute('SELECT * FROM observer_health'))


def _drained(observer):
    with observer.queue.all_tasks_done:
        assert observer.queue.all_tasks_done.wait_for(lambda: not observer.queue.unfinished_tasks, timeout=5)


def test_real_sqlite_lock_retries_then_saves_once(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    first_busy = threading.Event()

    class SignalsLock(Observer):
        def _write(self, row):
            try:
                super()._write(row)
            except sqlite3.OperationalError:
                first_busy.set()
                raise

    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = SignalsLock(path)
        try:
            callback = observer.callback('post_api_request')
            callback(api_request_id='retried')
            assert first_busy.wait(3)
            lock.rollback()
            callback(api_request_id='retried')
        finally:
            lock.rollback()
            assert observer.close()
    health = _health(path)
    assert health['retried'] >= 1
    assert health['duplicates'] == 1
    assert 'dropped' not in health
    assert summary(path)['requests'] == 2


def test_sqlite_lock_retries_are_bounded(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    monkeypatch.setenv('TOKENSCOPE_WRITE_RETRIES', '2')
    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = Observer(path)
        try:
            observer.callback('post_api_request')(api_request_id='lost')
            _drained(observer)
        finally:
            lock.rollback()
            # The writer may still be in SQLite's busy wait, which sleeps in whole seconds on some Windows builds;
            # this test checks retries are bounded (below), not shutdown speed.
            assert observer.close(timeout=15)
    health = _health(path)
    assert health['retried'] == 2
    assert health['retry_exhausted'] == health['dropped'] == 1
    assert 'permanent' not in health
    assert summary(path)['requests'] == 1


def test_abrupt_process_death_recovers_committed_wal_but_not_queue(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    ready = tmp_path / 'ready'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    worker = '''
import sys
import threading
from pathlib import Path
from tokenscope.observer import Observer

class Paused(Observer):
    def _write(self, row):
        if row and row[1] == 'lost':
            Path(sys.argv[2]).touch()
            threading.Event().wait(30)
        super()._write(row)

observer = Paused(sys.argv[1])
callback = observer.callback('post_api_request')
callback(api_request_id='committed')
callback(api_request_id='lost')
threading.Event().wait(30)
'''
    with reader(path) as snapshot:
        assert snapshot is not None
        assert snapshot.execute('SELECT count(*) FROM requests').fetchone()[0] == 1
        child = subprocess.Popen([sys.executable, '-c', worker, str(path), str(ready)])
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            assert path.with_name(path.name + '-wal').stat().st_size > 0
        finally:
            child.kill()
            child.wait(timeout=5)
    assert child.returncode != 0
    # On Windows, stale WAL/SHM after killing a writer can require read-write recovery.
    assert Observer(path).close()
    assert summary(path)['requests'] == 2
    observer = Observer(path)
    try:
        callback = observer.callback('post_api_request')
        callback(api_request_id='committed')
        callback(api_request_id='lost')
    finally:
        assert observer.close()
    assert summary(path)['requests'] == 3
    assert _health(path)['duplicates'] == 1


def test_invalid_profile_limit_disables_observation_without_touching_ledger(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'ledger.sqlite3'
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', 'PRIVATE')
    observer = Observer(path)
    observer.callback('post_api_request')(api_request_id='ignored')
    assert observer.close()
    assert not path.exists()
    assert 'observer disabled' in caplog.text
    assert 'PRIVATE' not in caplog.text


def test_idle_observer_waits_out_another_writer_without_errors(tmp_path, caplog):
    # A second process holding the write lock (a gateway beside a CLI, or the previous plugin instance during
    # a reload) must only postpone counter flushes and housekeeping: nothing is lost, so nothing is an error.
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = Observer(path)
        try:
            # Wait until counter flushes and a housekeeping pass have actually met the held lock.
            assert _wait_for(lambda: observer._counts['maintenance_deferred'] >= 1, observer._lock)
        finally:
            lock.rollback()
            assert observer.close(timeout=15)
    health = _health(path)
    assert health['worker_starts'] == 1  # deferred, then written once the lock was released
    assert health['maintenance_deferred'] >= 1
    assert not {'write_errors', 'maintenance_errors', 'dropped'} & set(health)
    assert 'busy' not in caplog.text


def _wait_for(condition, lock, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with lock:
            if condition():
                return True
        time.sleep(0.02)
    return False


def test_shutdown_waits_briefly_for_a_busy_ledger_to_save_counters(tmp_path, caplog, monkeypatch):
    # Hot-reload overlap at close: the other instance holds the lock while this one shuts down.
    monkeypatch.setattr(observer_module, 'FINAL_FLUSH_S', 5.0)
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    with closing(sqlite3.connect(path, check_same_thread=False)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = Observer(path)  # its only pending write is the worker_starts counter
        # Held for 1 s: longer than a shutdown that tries each step once (about 0.65 s, which then loses the
        # counter), well inside the 5 s budget given to a shutdown that keeps retrying.
        release = threading.Timer(1.0, lock.rollback)
        release.start()
        try:
            assert observer.close(timeout=15)
        finally:
            release.join()
    assert _health(path)['worker_starts'] == 1
    assert 'busy' not in caplog.text


def test_shutdown_against_a_held_lock_stays_within_timeout_and_says_so(tmp_path, caplog):
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = Observer(path)
        try:
            assert observer.close(timeout=1.5)  # True only if the worker finished inside the timeout
        finally:
            lock.rollback()
    assert 'health counters not saved' in caplog.text


def test_shutdown_on_a_slow_host_does_not_start_writes_it_cannot_finish(tmp_path, monkeypatch, caplog):
    # A loaded CI runner made each busy write take far longer than busy_timeout, and shutdown overran
    # close(). Simulate 0.4 s per attempt: shutdown must stop starting attempts that would end past the
    # deadline, and must not run housekeeping or unbounded flushes after stop.
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'seed'})
    write = Observer._write
    attempts = []  # started once close() was called; an idle flush before it (a stalled runner) is not shutdown's

    def slow_write(self, row):
        if self._stop.is_set():
            attempts.append(row)
        time.sleep(0.4)
        return write(self, row)

    monkeypatch.setattr(Observer, '_write', slow_write)
    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        observer = Observer(path)
        try:
            assert observer.close(timeout=1.5)  # True only if the worker finished inside the timeout
            # The flush deadline is 1.0 s. close() does not wake the worker, so its first attempt starts when the
            # 0.2 s queue wait ends and takes at least 0.45 s; a second could not finish in time and the
            # slowest-attempt prediction must skip it (without it, one starts near 0.75 s and ends near 1.25 s).
            # At least one is guaranteed by the log assertion below. Counted rather than timed: macOS runners
            # overshoot sleep by hundreds of ms, which made a wall-clock margin flaky.
            assert len(attempts) <= 1
        finally:
            lock.rollback()
    assert 'ledger busy at shutdown; health counters not saved' in caplog.text


def test_stopping_with_an_open_ledger_runs_no_unbounded_housekeeping(tmp_path, monkeypatch, caplog):
    # The CI overrun: with the ledger already open, the loop kept running housekeeping and an unbounded
    # flush after stop, before reaching the deadline-bounded shutdown path.
    path = tmp_path / 'ledger.sqlite3'
    monkeypatch.setattr(observer_module, 'MAINTAIN_BUSY_S', 0.0)
    monkeypatch.setattr(observer_module, 'MAINTAIN_IDLE_S', 0.0)  # housekeeping is always due
    observer = Observer(path)
    observer.callback('post_api_request')(api_request_id='opens-the-ledger')
    assert _wait_for(lambda: observer._db is not None and not observer._counts, observer._lock)
    write, maintain = Observer._write, observer_module.maintain
    after_close = []  # work started once close() was called

    def slow_write(self, row):
        if self._stop.is_set():
            after_close.append('write')
        time.sleep(0.4)
        return write(self, row)

    in_maintain = threading.Event()

    def slow_maintain(*args):
        if observer._stop.is_set():
            after_close.append('maintain')
        in_maintain.set()
        time.sleep(0.4)
        return maintain(*args)

    monkeypatch.setattr(Observer, '_write', slow_write)
    monkeypatch.setattr(observer_module, 'maintain', slow_maintain)
    with closing(sqlite3.connect(path)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        with observer._lock:
            observer._counts['retried'] += 1  # something to flush, so shutdown has to try
        in_maintain.clear()
        assert in_maintain.wait(5)  # close() lands while housekeeping is running, the worst moment
        try:
            assert observer.close(timeout=1.5)  # True only if the worker finished inside the timeout
            # The housekeeping in flight ends about 0.4 s into the 1.0 s flush deadline. One busy write fits; a
            # second would not, and no new housekeeping may start. Counted rather than timed: macOS runners
            # overshoot sleep by hundreds of ms, which made a wall-clock margin flaky.
            assert after_close.count('maintain') == 0
            assert after_close.count('write') <= 1
        finally:
            lock.rollback()
    assert 'health counters not saved' in caplog.text


def test_unbounded_close_saves_counters_after_a_long_drain(tmp_path, monkeypatch):
    # close(timeout=None) waits as long as the drain takes, so the final flush gets its own FINAL_FLUSH_S
    # from the end of the drain. The last row is a duplicate: its counter is only saved by that flush.
    path = tmp_path / 'ledger.sqlite3'
    monkeypatch.setattr(observer_module, 'FINAL_FLUSH_S', 0.3)
    write = Observer._write

    def slow_write(self, row):
        time.sleep(0.2)
        return write(self, row)

    monkeypatch.setattr(Observer, '_write', slow_write)
    observer = Observer(path)
    callback = observer.callback('post_api_request')
    for request in ('a', 'b', 'c', 'c'):
        callback(api_request_id=request)
    result = []
    closer = threading.Thread(target=lambda: result.append(observer.close(timeout=None)), daemon=True)
    closer.start()
    closer.join(10)  # a regression must fail here, not hang the suite
    assert result == [True]
    assert _health(path)['duplicates'] == 1


def test_overlapping_observers_on_one_ledger_never_double_count(tmp_path):
    # Hot-reload overlap: old and new instances both see the same events while they share the ledger.
    path = tmp_path / 'ledger.sqlite3'
    observers = [Observer(path), Observer(path)]
    ids = [f'request-{i}' for i in range(100)]

    def feed(observer):
        callback = observer.callback('post_api_request')
        for request_id in ids:
            callback(api_request_id=request_id, started_at=1.0)

    threads = [threading.Thread(target=feed, args=(observer,)) for observer in observers]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            assert not thread.is_alive()
    finally:
        for observer in observers:
            assert observer.close(timeout=15)
    saved = summary(path)['requests']
    health = _health(path)
    dropped = health.get('dropped', 0)
    assert saved <= len(ids)
    assert saved + health.get('duplicates', 0) + dropped == 2 * len(ids)  # every submission accounted once
    assert health.get('write_errors', 0) == health.get('retry_exhausted', 0) == dropped  # errors mean lost rows
    assert 'maintenance_errors' not in health and 'permanent' not in health
    assert health['worker_starts'] == 2
