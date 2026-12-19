"""Review fixes in core: concurrent v3->v4 upgrade, error text redaction, the cached split-column check, study mode at
the size ceiling. Every ledger lives under tmp_path."""
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from tokenscope import core, sdk
from tokenscope.core import record

NOW = time.time()
CEILING = 512 * 1024


def v3_ledger(path, rows=3):
    """A real ledger as 0.9 wrote it (schema 3: no split columns, no ledger_meta), built by downgrading a new one."""
    for i in range(rows):
        record(path, 'post_api_request', {'api_request_id': f'old{i}', 'started_at': NOW + i, 'model': 'm'})
    with closing(sqlite3.connect(path)) as db:
        for col in core.SPLIT_COLUMNS:
            db.execute(f'ALTER TABLE requests DROP COLUMN {col}')
        db.execute('DROP TABLE ledger_meta')
        db.execute('PRAGMA user_version = 3')
        db.commit()
    return path


def test_two_connections_upgrading_one_v3_ledger_at_once_never_clash(tmp_path):
    """Steps and the user_version bump share one BEGIN IMMEDIATE transaction: the loser waits, re-reads the version
    and runs nothing, so ALTER TABLE ADD COLUMN is never repeated ('duplicate column name')."""
    for round_ in range(8):
        path = v3_ledger(tmp_path / f'ledger{round_}.sqlite3')
        barrier, errors = threading.Barrier(2), []

        def open_it():
            try:
                barrier.wait(10)
                for _ in range(200):  # connect_writer re-raises a busy open by design; callers retry it
                    try:
                        core.connect_writer(path).close()
                        return
                    except sqlite3.OperationalError as error:
                        if not core._busy_error(error):
                            raise
                        time.sleep(0.01)
                errors.append('still busy after 200 retries')
            except Exception as error:  # noqa: BLE001 - the test reports whatever the opener raised
                errors.append(repr(error))
        threads = [threading.Thread(target=open_it) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert errors == []
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == core.LEDGER_SCHEMA_VERSION
            names = [r[1] for r in db.execute('PRAGMA table_info(requests)')]
            assert all(names.count(c) == 1 for c in core.SPLIT_COLUMNS)
            assert db.execute('SELECT count(*) FROM requests').fetchone()[0] == 3


@pytest.mark.parametrize('message, hidden', [
    (r'cannot open \\fileserver\share\alice\ledger.sqlite3 now', ['fileserver', 'alice', 'share']),
    ('unable to open ~/.hermes/alice/ledger.sqlite3', ['alice', '.hermes']),
    (r'unable to open ~\alice\ledger.sqlite3', ['alice']),
    (r"unable to open 'C:\Users\Alice Smith\ledger.sqlite3' (disk full)", ['Alice', 'Smith']),
    ('unable to open "/home/bob smith/x y/ledger.sqlite3" (disk full)', ['bob', 'smith']),
    (r'no such file profiles\alice\ledger.sqlite3', ['alice', 'profiles']),
    ('no such file profiles/alice/ledger.sqlite3', ['alice', 'profiles']),
    ('z' * 180 + r' open C:\Users\alice\ledger.sqlite3', ['alice', 'Users']),  # redacted before the cut, never half a path
], ids=['unc', 'tilde-posix', 'tilde-windows', 'quoted-windows-space', 'quoted-posix-space', 'relative-backslash',
        'relative-slash', 'before-truncation'])
def test_error_text_redacts_these_paths(message, hidden):
    text = core.error_text(OSError(message))
    assert '<path' in text and len(text) <= core.ERROR_TEXT_MAX
    for word in hidden:
        assert word not in text, text


def test_error_text_keeps_prose_that_only_looks_like_a_path():
    assert core.error_text(OSError('disk I/O error')) == 'OSError: disk I/O error'
    assert core.error_text(OSError('read/write failed')) == 'OSError: read/write failed'


def test_split_columns_are_checked_once_per_connection(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    with closing(core.connect_writer(path)) as db:
        checks = []
        db.set_trace_callback(lambda sql: checks.append(sql) if 'table_info(requests)' in sql else None)
        for i in range(3):
            row = sdk._row(sdk.validate({'agent': 'a', 'event_id': f'e{i}', 'outcome': 'success', 'started_at': NOW,
                                         'input_tokens': 10, 'cached_input_tokens': 0, 'cache_write_tokens': 4,
                                         'output_tokens': 1, 'cache_write_5m_tokens': 1, 'cache_write_1h_tokens': 3}))
            with core.writer_transaction(db):
                core.insert(db, row, 60)
        assert len(checks) == 1
        assert db.execute('SELECT count(*) FROM requests WHERE cache_write_1h_tokens = 3').fetchone()[0] == 3


def test_a_ledger_without_split_columns_is_not_cached_as_having_them(tmp_path):
    path = v3_ledger(tmp_path / 'ledger.sqlite3', rows=1)  # what a failed migration leaves behind
    row = sdk._row(sdk.validate({'agent': 'a', 'event_id': 'e', 'outcome': 'success', 'started_at': NOW,
                                 'input_tokens': 10, 'cached_input_tokens': 0, 'cache_write_tokens': 4,
                                 'output_tokens': 1, 'cache_write_5m_tokens': 1, 'cache_write_1h_tokens': 3}))
    with closing(core._Connection(str(path))) as db:
        assert not core._has_split(db) and not core._has_split(db) and db.has_split is False
        with db:
            assert core.insert(db, row, 60)  # the split is dropped, the row lands
        with db:
            db.execute('ALTER TABLE requests ADD COLUMN cache_write_5m_tokens INTEGER')
            db.execute('ALTER TABLE requests ADD COLUMN cache_write_1h_tokens INTEGER')
        assert core._has_split(db) and db.has_split is True


def test_study_mode_at_the_size_ceiling_refuses_new_rows_and_keeps_the_old(tmp_path, monkeypatch):
    """No mocked ledger_bytes: a real ledger fills a real 512 KiB ceiling."""
    monkeypatch.setenv('TOKENSCOPE_STUDY', '1')
    monkeypatch.setenv('TOKENSCOPE_MAX_BYTES', str(CEILING))
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '1')
    path = tmp_path / 'ledger.sqlite3'
    assert record(path, 'post_api_request', {'api_request_id': 'first', 'started_at': NOW})
    later = time.time() + 100  # real clock: receipts are stamped with it, not with this module's import time
    monkeypatch.setattr(time, 'time', lambda: later)  # every receipt so far has expired
    refused, stored = 0, 1
    for i in range(2000):
        try:
            stored += bool(record(path, 'post_api_request', {'api_request_id': f'r{i}', 'started_at': NOW + 100 + i,
                                                             'model': 'x' * 200}))
        except core.LedgerFull:
            refused += 1
            break
    assert refused == 1 and stored < 2000  # the ceiling stopped the writes
    with closing(core.connect_writer(path, max_bytes=10 * 1024**2)) as db:
        core.maintain(db, path.resolve(), 10 * 1024**2)
        assert db.execute("SELECT count(*) FROM requests WHERE request_id = 'first'").fetchone()[0] == 1  # not pruned
        assert db.execute('SELECT count(*) FROM requests').fetchone()[0] == stored
    assert core.ledger_bytes(path) <= CEILING
