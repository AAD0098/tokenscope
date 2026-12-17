import sqlite3
import threading
import time
from contextlib import closing

import pytest

from tokenscope import core
from tokenscope.observer import Observer


HOOK = 'post_api_request'


def _close_until(path, requests):
    """Start and close an Observer until the ledger holds `requests` rows. Shutdown housekeeping is optional: close()
    skips it when little of its time is left, so on a slow machine one cycle may prune nothing."""
    for _ in range(20):
        assert Observer(path).close()
        if core.summary(path)['requests'] == requests:
            return
    raise AssertionError(f"{core.summary(path)['requests']} requests left, expected {requests}")


def test_retention_uses_receipt_time_and_preserves_replay_window(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '100')
    old = {'api_request_id': 'first', 'started_at': 1}
    unknown_time = {'api_request_id': 'second'}
    assert core.record(path, HOOK, old)
    now += 50
    assert core.record(path, HOOK, unknown_time)
    now += 50
    assert not core.record(path, HOOK, old)
    now += 1
    _close_until(path, 1)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT request_id FROM requests').fetchall() == [('second',)]
        assert dict(db.execute('SELECT * FROM observer_health'))['pruned'] == 1
    assert not core.record(path, HOOK, unknown_time)


def test_disk_admission_counts_sidecar_and_preserves_replays(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    monkeypatch.setenv('TOKENSCOPE_MAX_BYTES', str(4 * 1024 * 1024))
    request = {'api_request_id': 'saved'}
    assert core.record(path, HOOK, request)
    # A separate sidecar (not a SQLite rollback journal) uses remaining headroom.
    with (tmp_path / 'ledger.sqlite3.reserve').open('wb') as sidecar:
        sidecar.truncate(4 * 1024 * 1024)
    assert not core.record(path, HOOK, request)
    with pytest.raises(sqlite3.DatabaseError, match='budget'):
        core.record(path, HOOK, {'api_request_id': 'rejected'})
    assert core.summary(path)['requests'] == 1


def test_simultaneous_writers_respect_budget_while_reader_pins_wal(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    limit = 384 * 1024
    monkeypatch.setenv('TOKENSCOPE_MAX_BYTES', str(limit))
    assert core.record(path, HOOK, {'api_request_id': 'seed'})

    def submit(observer, prefix):
        callback = observer.callback(HOOK)
        for i in range(32):
            callback(api_request_id=f'{prefix}-{i}')
        callback(api_request_id='seed')

    observers = [Observer(path), Observer(path)]
    submitters = [threading.Thread(target=submit, args=(observer, str(i))) for i, observer in enumerate(observers)]
    try:
        with core.reader(path) as snapshot:
            assert snapshot is not None
            assert snapshot.execute('SELECT count(*) FROM requests').fetchone()[0] == 1
            for thread in submitters:
                thread.start()
            for thread in submitters:
                thread.join(timeout=5)
                assert not thread.is_alive()
            for observer in observers:
                with observer.queue.all_tasks_done:
                    assert observer.queue.all_tasks_done.wait_for(lambda: not observer.queue.unfinished_tasks, timeout=5)
            wal = path.with_name(path.name + '-wal')
            shm = path.with_name(path.name + '-shm')
            assert wal.stat().st_size > 0 and shm.stat().st_size > 0
            assert path.stat().st_size + wal.stat().st_size + shm.stat().st_size <= limit
            assert snapshot.execute('SELECT count(*) FROM requests').fetchone()[0] == 1
            assert core.summary(path)['requests'] > 1
    finally:
        for observer in observers:
            assert observer.close()
    with core.reader(path) as db:
        assert db is not None
        health = dict(db.execute('SELECT * FROM observer_health'))
        count = db.execute('SELECT count(*) FROM requests').fetchone()[0]
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    assert health['worker_starts'] == health['duplicates'] == 2
    # Budget drops must happen. Two writers can also exhaust lock retries on a slow host (counted separately);
    # nothing may fail permanently, and every row is either stored or counted.
    assert health['disk_dropped'] > 0 and 'permanent' not in health
    assert health['dropped'] == health['disk_dropped'] + health.get('retry_exhausted', 0)
    assert count + health['dropped'] == 65
    assert core.record(path, HOOK, {'api_request_id': 'after-checkpoint'})


def test_reader_pinned_wal_keeps_fast_housekeeping_only_when_large(tmp_path):
    # A long-lived reader stops the checkpoint truncating the WAL. Housekeeping stays on the fast
    # cadence only while that WAL matters to the disk budget, so an idle observer does not take the
    # write lock every second just because a dashboard is open.
    path = tmp_path / 'ledger.sqlite3'
    assert core.record(path, HOOK, {'api_request_id': 'a'})
    with closing(sqlite3.connect(path)) as pin, closing(core.connect_writer(path)) as db:
        pin.execute('BEGIN')
        pin.execute('SELECT count(*) FROM requests').fetchone()  # snapshot taken before the next write
        with db:
            core.insert(db, core.project(HOOK, {'api_request_id': 'b'}), 3600)
        assert core.maintain(db, path, 10 ** 9) is False  # small WAL against a large budget: idle cadence
        assert core.maintain(db, path, 64) is True  # same WAL against a tiny budget: keep going
        pin.rollback()
        assert core.maintain(db, path, 64) is False  # reader gone: the checkpoint truncates


def test_reader_pinned_wal_is_judged_by_file_size_not_current_frames(tmp_path):
    # A checkpoint that resets the log does not shrink the -wal file, and the disk budget counts the file.
    # A few new frames written into a large file must still count as a large pinned WAL.
    path = tmp_path / 'ledger.sqlite3'
    with closing(core.connect_writer(path)) as db:
        for i in range(300):
            with db:
                core.insert(db, core.project(HOOK, {'api_request_id': f'grow-{i}'}), 3600)
        assert db.execute('PRAGMA wal_checkpoint(RESTART)').fetchone()[0] == 0  # log resets; file stays
        wal_size = path.with_name(path.name + '-wal').stat().st_size
        page = db.execute('PRAGMA page_size').fetchone()[0]
        with closing(sqlite3.connect(path)) as pin:
            pin.execute('BEGIN')
            pin.execute('SELECT count(*) FROM requests').fetchone()
            with db:
                core.insert(db, core.project(HOOK, {'api_request_id': 'after-reset'}), 3600)
            budget = wal_size * 4  # an eighth of it is half the file...
            frames = db.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()[1]
            assert frames * (page + 24) < budget // 8  # ...but the frames in the current log are far fewer
            assert core.maintain(db, path, budget) is True
            pin.rollback()


def test_migration_preserves_old_identity_for_full_window(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    payload = {'api_request_id': 'legacy', 'started_at': 1}
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(core.SCHEMA.split('CREATE TABLE IF NOT EXISTS request_receipts')[0])
        row = core.project(HOOK, payload)
        db.execute(f"INSERT INTO requests VALUES ({','.join('?' for _ in row)})", row)
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '100')
    assert Observer(path).close()
    now += 100
    assert Observer(path).close()
    assert core.summary(path)['requests'] == 1
    assert not core.record(path, HOOK, payload)
    now += 1
    _close_until(path, 0)


def test_shorter_runtime_window_does_not_expire_existing_replay_keys(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '100')
    old = {'api_request_id': 'old'}
    assert core.record(path, HOOK, old)
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '1')
    assert core.record(path, HOOK, {'api_request_id': 'new'})
    now += 2
    _close_until(path, 1)
    assert not core.record(path, HOOK, old)


def test_maintain_survives_a_ledger_without_a_retention_row(tmp_path):
    """Ledgers written by `tokenscope demo` before 0.8.1 have the table but no row; housekeeping must not crash
    (it runs on the observer's writer thread, so an exception there stops all recording)."""
    path = tmp_path / 'ledger.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        for statement in core.SCHEMA.strip().split(';')[:-1]:
            db.execute(statement)
        db.commit()
    db = core.connect_writer(path, max_bytes=64 * 1024 * 1024, retention_seconds=60)
    try:
        assert db.execute('SELECT COUNT(*) FROM ledger_retention').fetchone()[0] == 0  # the case under test
        core.maintain(db, path, 64 * 1024 * 1024)
    finally:
        db.close()


def test_demo_ledgers_carry_the_retention_row(tmp_path):
    from tokenscope.cli import main
    assert main(['demo', '--out', str(tmp_path / 'demo'), '--anchor', 'fixed']) == 0
    for ledger in (tmp_path / 'demo').rglob('ledger.sqlite3'):
        with closing(sqlite3.connect(ledger)) as db:
            assert db.execute('SELECT COUNT(*) FROM ledger_retention').fetchone()[0] == 1
