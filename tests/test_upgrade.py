"""Upgrading the plugin must keep every profile ledger.

The ledger lives at ``<HERMES_HOME>/tokenscope/ledger.sqlite3``, outside the plugin folder, so
`hermes plugins update` / remove + install replace code only. These tests freeze each schema that
has shipped and check that the current observer, writers and readers keep the rows in it.
Do not edit the frozen schemas: add a new constant when the schema changes.
"""

import hashlib
import json
import sqlite3
import time
from contextlib import closing

import pytest

from tokenscope import core
from tokenscope.cli import main
from tokenscope.observer import Observer

HOOK = 'post_api_request'
_REQUESTS = '''CREATE TABLE IF NOT EXISTS requests (
    event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, kind TEXT NOT NULL,
    outcome TEXT NOT NULL, session_id TEXT, turn_id TEXT, hermes_task_id TEXT,
    provider TEXT, model TEXT, api_mode TEXT, aux_task TEXT, started_at REAL,
    ended_at REAL, retry_count INTEGER, error_type TEXT, status_code INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER,
    cache_write_tokens INTEGER, reasoning_tokens INTEGER
);
CREATE TABLE IF NOT EXISTS task_bindings (hermes_task_id TEXT PRIMARY KEY, task_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observer_health (name TEXT PRIMARY KEY, count INTEGER NOT NULL);
'''
# 4ab1b72 (2026-12-01): first observe-only baseline, no retention tables.
SCHEMA_BASELINE = _REQUESTS
# 8ec4978 (2026-12-01) through 0.2.0 / the installed 0.1.0 copy: receipt-time retention.
SCHEMA_RETENTION = _REQUESTS + '''CREATE TABLE IF NOT EXISTS request_receipts (event_id TEXT PRIMARY KEY, retain_until REAL NOT NULL);
CREATE INDEX IF NOT EXISTS request_receipts_expiry ON request_receipts(retain_until);
CREATE TABLE IF NOT EXISTS ledger_retention (legacy_retain_until REAL);
'''
OLD_ROWS = 200
OLD_HEALTH = {'worker_starts': 7, 'duplicates': 3, 'write_errors': 64, 'maintenance_errors': 288}


def _payload(i):
    return {'api_request_id': f'old-{i}', 'session_id': f'session-{i % 5}', 'turn_id': f'turn-{i}',
            'task_id': 'hermes-task' if i % 2 else None, 'model': 'claude-sonnet-5-5', 'started_at': 1000.0 + i,
            'ended_at': 1001.0 + i, 'usage': {'input_tokens': 10, 'cache_read_tokens': 90, 'cache_write_tokens': 0,
                                               'output_tokens': 5}}


def _old_row(i):
    """A row exactly as every shipped writer stored `_payload(i)`, built without today's code.

    The event identity (sha256 of hook, session, request id, start time) is frozen here on purpose: if a
    change alters it, replays of pre-upgrade events would stop deduplicating, and the test catches that.
    """
    event_id = hashlib.sha256(json.dumps([HOOK, f'session-{i % 5}', f'old-{i}', 1000.0 + i]).encode()).hexdigest()
    return (event_id, f'old-{i}', 'main', 'success', f'session-{i % 5}', f'turn-{i}',
            'hermes-task' if i % 2 else None, None, 'claude-sonnet-5-5', None, None, 1000.0 + i, 1001.0 + i,
            None, None, None, 100, 5, 90, 0, None)


def _old_ledger(path, schema, now):
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        with db:
            db.executescript(schema)
            for i in range(OLD_ROWS):
                row = _old_row(i)
                db.execute(f"INSERT INTO requests VALUES ({','.join('?' for _ in row)})", row)
                if schema is not SCHEMA_BASELINE:
                    db.execute('INSERT INTO request_receipts VALUES (?, ?)', (row[0], now + 86400))
            if schema is not SCHEMA_BASELINE:
                db.execute('INSERT INTO ledger_retention VALUES (NULL)')
            db.executemany('INSERT INTO observer_health VALUES (?, ?)', OLD_HEALTH.items())
            db.execute("INSERT INTO task_bindings VALUES ('hermes-task', 'migration')")


def _snapshot(path):
    with core.reader(path) as db:
        return (sorted(tuple(r) for r in db.execute(f"SELECT {', '.join(core.REQUEST_COLUMNS)} FROM requests")),
                dict(db.execute('SELECT name, count FROM observer_health')),
                db.execute('SELECT * FROM task_bindings').fetchall())


@pytest.mark.parametrize('schema', [SCHEMA_BASELINE, SCHEMA_RETENTION], ids=['baseline', 'retention'])
def test_upgrade_keeps_rows_counters_and_bindings(tmp_path, monkeypatch, capsys, schema):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    _old_ledger(path, schema, now)
    rows, health, bindings = _snapshot(path)
    assert len(rows) == OLD_ROWS

    # Readers work on an old ledger before any writer has migrated it.
    assert core.summary(path)['requests'] == OLD_ROWS
    assert main(['--db', str(path), 'stats']) == 0
    assert json.loads(capsys.readouterr().out)['coverage']['attribution']['explicit'] == OLD_ROWS // 2

    observer = Observer(path)
    callback = observer.callback(HOOK)
    callback(**_payload(0))  # a replay of an old event stays a duplicate
    callback(api_request_id='new-0', started_at=now)
    assert observer.close(timeout=15)

    new_rows, new_health, new_bindings = _snapshot(path)
    assert set(rows) <= set(new_rows) and len(new_rows) == OLD_ROWS + 1  # old rows kept bit for bit
    assert new_bindings == bindings
    added = {'worker_starts': 1, 'duplicates': 1}  # this run's start and its replay
    for name, count in health.items():
        assert new_health[name] == count + added.get(name, 0)  # counters carried over, not reset
    with core.reader(path) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        legacy, = db.execute('SELECT legacy_retain_until FROM ledger_retention').fetchone()
    # Baseline rows have no receipt time: they get one full retention window from the upgrade.
    assert legacy == (now + core.retention_window() if schema is SCHEMA_BASELINE else None)

    # A second start (gateway restart after the update) changes nothing that was already there.
    assert Observer(path).close(timeout=15)
    assert set(new_rows) <= set(_snapshot(path)[0])


def test_upgrade_never_expires_rows_inside_their_window(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '100')
    _old_ledger(path, SCHEMA_BASELINE, now)
    assert Observer(path).close(timeout=15)
    now += 100
    assert Observer(path).close(timeout=15)
    assert core.summary(path)['requests'] == OLD_ROWS
    now += 1
    # Housekeeping prunes bounded batches of 32, and shutdown housekeeping is optional (skipped when close() has
    # little time left), so a cycle prunes 0-2 batches: keep cycling, with a cap, rather than assume one per cycle.
    for _ in range(4 * (OLD_ROWS // 32 + 2)):
        assert Observer(path).close(timeout=15)
        if core.summary(path)['requests'] == 0:
            break
    assert core.summary(path)['requests'] == 0
    with core.reader(path) as db:
        assert dict(db.execute('SELECT name, count FROM observer_health'))['pruned'] == OLD_ROWS


# First pre-release draft of the 0.3 fingerprint table (feat/cache-bust before review; never in a release). Kept
# frozen: a ledger written by it gains the later columns and the expiry index in place.
SCHEMA_CACHE_FINGERPRINTS = SCHEMA_RETENTION + '''CREATE TABLE IF NOT EXISTS cache_fingerprints (
    session_id TEXT NOT NULL, api_request_id TEXT NOT NULL, started_at REAL, key_id TEXT,
    system_hash TEXT, tools_hash TEXT, history_hash TEXT, history_prefix_hash TEXT,
    message_count INTEGER, prev_message_count INTEGER, tool_count INTEGER, tools_diff TEXT,
    retain_until REAL NOT NULL, PRIMARY KEY (session_id, api_request_id)
);
'''


@pytest.mark.parametrize('schema', [SCHEMA_BASELINE, SCHEMA_RETENTION], ids=['baseline', 'retention'])
def test_upgrade_adds_fingerprint_table_and_a_reader_of_the_old_schema_still_works(tmp_path, schema):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    _old_ledger(path, schema, now)
    rows, _, _ = _snapshot(path)
    with core.reader(path) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='cache_fingerprints'").fetchone() is None
    from tokenscope.cachebust import report
    assert report(path)['fingerprint_rows'] == 0  # the new reader copes with a ledger no writer has migrated

    assert Observer(path).close(timeout=15)  # any new writer start migrates
    with core.reader(path) as db:
        columns = [r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')]
    assert tuple(columns) == core.FINGERPRINT_COLUMNS
    with core.reader(path) as db:
        assert core._has_table(db, 'cache_fingerprints_expiry')  # the expiry index
    assert set(rows) <= set(_snapshot(path)[0])
    # What an older plugin version does against a ledger that has the new table: it ignores it.
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT count(*) FROM requests').fetchone()[0] == OLD_ROWS
    assert core.summary(path)['requests'] == OLD_ROWS


def test_new_schema_ledger_reopens_unchanged(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    _old_ledger(path, SCHEMA_CACHE_FINGERPRINTS, now)
    before = _snapshot(path)
    assert Observer(path).close(timeout=15)
    assert set(before[0]) <= set(_snapshot(path)[0])
    with core.reader(path) as db:
        assert tuple(r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')) == core.FINGERPRINT_COLUMNS
        assert core._has_table(db, 'cache_fingerprints_expiry')


def test_ledger_over_budget_still_opens_after_upgrade_and_recovers(tmp_path, monkeypatch):
    """The fingerprint migration is not gated by the disk budget, so a ledger over it (here: a WAL left behind by a
    crash, which another open connection stops SQLite reclaiming on close) still opens. Housekeeping then
    checkpoints and prunes, as it did before the table existed."""
    path = tmp_path / 'ledger.sqlite3'
    now = time.time()
    _old_ledger(path, SCHEMA_RETENTION, now)
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        pages, page = db.execute('PRAGMA page_count').fetchone()[0], db.execute('PRAGMA page_size').fetchone()[0]
    # admit()'s estimate for this ledger with an empty WAL, plus room for the migration and one prune batch
    budget = core.ledger_bytes(path) + 2 * pages * (page + 24) + 96 * 1024 + 64 * 1024
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute('PRAGMA wal_autocheckpoint=0')
        for i in range(60):  # rewrite pages and end where they started: only the WAL grows
            db.execute('UPDATE requests SET model = ?', ('scratch' if i % 2 == 0 else 'claude-sonnet-5-5',))
        wal = (tmp_path / 'ledger.sqlite3-wal').read_bytes()  # what a crash would leave behind
    (tmp_path / 'ledger.sqlite3-wal').write_bytes(wal)
    monkeypatch.setenv('TOKENSCOPE_MAX_BYTES', str(budget))
    monkeypatch.setattr(time, 'time', lambda: now + 2 * 86400)  # every old row has expired
    with closing(sqlite3.connect(path)) as other:  # e.g. an idle dashboard or CLI connection
        assert other.execute('SELECT count(*) FROM requests').fetchone()[0] == OLD_ROWS
        assert core.ledger_bytes(path) > budget
        with pytest.raises(core.LedgerFull):  # what gating the new table on the budget refused
            core.admit(other, path, budget)
        for _ in range(3):
            assert Observer(path).close(timeout=15)
        assert core.ledger_bytes(path) <= budget
    with core.reader(path) as db:
        assert core._has_table(db, 'cache_fingerprints')
        left = db.execute('SELECT count(*) FROM requests').fetchone()[0]
        counts = dict(db.execute('SELECT name, count FROM observer_health'))
    assert left < OLD_ROWS and counts['pruned'] == OLD_ROWS - left


# The schema as 0.6 through 0.8 wrote it, before versioning: every table, the later fingerprint columns and indexes.
# Frozen like the others; a ledger from these releases carries user_version 0 and must be recognised by its tables.
SCHEMA_FINGERPRINTS_TIMING = SCHEMA_CACHE_FINGERPRINTS.replace(
    'retain_until REAL NOT NULL, PRIMARY KEY', '''retain_until REAL NOT NULL, prev_api_request_id TEXT,
    cache_ttl_s INTEGER, cache_ttl_min_s INTEGER, PRIMARY KEY''') + '''CREATE INDEX IF NOT EXISTS cache_fingerprints_expiry
    ON cache_fingerprints(retain_until);
CREATE TABLE IF NOT EXISTS request_timing (event_id TEXT PRIMARY KEY, first_chunk_at REAL, finish_reason TEXT) WITHOUT ROWID;
'''
FROZEN = [SCHEMA_BASELINE, SCHEMA_RETENTION, SCHEMA_CACHE_FINGERPRINTS, SCHEMA_FINGERPRINTS_TIMING]
FROZEN_IDS = ['baseline', 'retention', 'draft-fingerprints', 'fingerprints-timing']
# The steps an unversioned ledger of each schema is missing (core.UPGRADE_STEPS numbers).
STEPS_NEEDED = [[2, 3, 4], [3, 4], [3, 4], [4]]


def _version(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('PRAGMA user_version').fetchone()[0]


def _count_steps(monkeypatch):
    ran = []
    monkeypatch.setattr(core, 'UPGRADE_STEPS', tuple(
        (n, lambda db, seconds, n=n, step=step: (ran.append(n), step(db, seconds))[1])
        for n, step in core.UPGRADE_STEPS))
    return ran


@pytest.mark.parametrize(('schema', 'needed'), list(zip(FROZEN, STEPS_NEEDED)), ids=FROZEN_IDS)
def test_every_frozen_schema_upgrades_to_current_and_is_stamped(tmp_path, monkeypatch, schema, needed):
    path = tmp_path / 'ledger.sqlite3'
    _old_ledger(path, schema, time.time())
    before = _snapshot(path)
    assert _version(path) == 0
    ran = _count_steps(monkeypatch)
    core.connect_writer(path).close()
    assert ran == needed  # only what the tables lacked: nothing is re-run on a ledger that already has it
    assert _version(path) == core.LEDGER_SCHEMA_VERSION
    assert _snapshot(path) == before  # rows, counters and bindings bit for bit
    with core.reader(path) as db:
        assert tuple(r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')) == core.FINGERPRINT_COLUMNS
        assert core._has_table(db, 'request_timing') and core._has_table(db, 'cache_fingerprints_expiry')
        assert db.execute('SELECT count(*) FROM ledger_retention').fetchone()[0] == 1
        assert core._has_table(db, 'requests_started')


def test_fresh_ledger_is_created_at_the_current_version_and_reopen_is_a_noop(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    ran = _count_steps(monkeypatch)
    core.connect_writer(path).close()
    assert _version(path) == core.LEDGER_SCHEMA_VERSION == max(n for n, _ in core.UPGRADE_STEPS)
    assert ran == [1, 2, 3, 4]
    ran.clear()
    before = path.read_bytes()
    core.connect_writer(path).close()
    assert ran == [] and _version(path) == core.LEDGER_SCHEMA_VERSION
    assert path.read_bytes() == before


def test_a_second_opener_arriving_mid_upgrade_applies_no_step_twice(tmp_path, monkeypatch):
    """The other process opens and finishes between this one's version check and its write lock."""
    path = tmp_path / 'ledger.sqlite3'
    _old_ledger(path, SCHEMA_BASELINE, time.time())
    ran = _count_steps(monkeypatch)
    real, raced = core.writer_transaction, []

    def racing(db):
        if not raced:
            raced.append(True)
            core.connect_writer(path).close()  # the rival gets the lock first
        return real(db)
    monkeypatch.setattr(core, 'writer_transaction', racing)
    core.connect_writer(path).close()
    assert raced and ran == [2, 3, 4]  # each once, by the rival
    assert _version(path) == core.LEDGER_SCHEMA_VERSION
    with core.reader(path) as db:
        assert db.execute('SELECT count(*) FROM ledger_retention').fetchone()[0] == 1


def test_a_ledger_from_a_newer_tokenscope_is_read_but_never_written(tmp_path, monkeypatch, caplog, capsys):
    from tokenscope import sdk
    home = tmp_path / 'home'
    path = sdk.ledger_path(home, 'bot')
    event = {'agent': 'bot', 'event_id': 'e1', 'outcome': 'success', 'started_at': 5.0, 'ended_at': 6.0}
    assert sdk.record(event, home)
    newer = core.LEDGER_SCHEMA_VERSION + 1
    with closing(sqlite3.connect(path)) as db:
        db.execute(f'PRAGMA user_version = {newer}')
    before = (_snapshot(path), _version(path))
    monkeypatch.setattr(core, '_newer_warned', False)
    caplog.set_level('WARNING')

    observer = Observer(path)
    for i in range(5):
        observer.callback(HOOK)(**_payload(i))  # the Hermes hook never raises
    assert observer.close(timeout=15)
    for i in range(3):
        with sdk.track('bot', home=home) as call:  # nor does the SDK's context manager
            call['model'] = f'm{i}'
    with pytest.raises(core.LedgerTooNew):  # a direct write says so, for the CLI handlers that already catch sqlite3.Error
        sdk.record_many([{**event, 'event_id': 'e2'}], home)
    with pytest.raises(core.LedgerTooNew):
        core.connect_writer(path)

    warnings = [r for r in caplog.records if 'newer tokenscope' in r.getMessage()]
    assert len(warnings) == 1 and 'Upgrade tokenscope' in warnings[0].getMessage()  # once per process, not per call
    assert not [r for r in caplog.records if r is not warnings[0] and r.levelname == 'WARNING']
    assert (_snapshot(path), _version(path)) == before  # no row, counter or version changed
    assert core.summary(path)['requests'] == 1  # read-only reports still work
    assert main(['--db', str(path), 'stats']) == 0
    assert json.loads(capsys.readouterr().out)['requests'] == 1
    assert main(['--db', str(path), 'doctor']) == 1  # flagged
    health = json.loads(capsys.readouterr().out)
    assert health['schema_version'] == newer and health['schema_supported'] == core.LEDGER_SCHEMA_VERSION


def test_doctor_shows_the_schema_version_of_a_current_ledger(tmp_path, capsys):
    path = tmp_path / 'ledger.sqlite3'
    core.connect_writer(path).close()
    assert main(['--db', str(path), 'doctor']) == 0
    health = json.loads(capsys.readouterr().out)
    assert health['schema_version'] == health['schema_supported'] == core.LEDGER_SCHEMA_VERSION


def test_released_steps_run_exactly_the_frozen_ddl():
    def statements(ddl):  # the steps run these; leading whitespace is not DDL
        return [s.strip() for s in ddl.split(';')]
    assert statements(core.SCHEMA_V1) == statements(SCHEMA_BASELINE)
    assert statements(core.SCHEMA_V1 + core.SCHEMA_V2) == statements(SCHEMA_RETENTION) == statements(core.SCHEMA)


def test_cachebust_off_on_a_newer_ledger_says_to_upgrade_not_retention(tmp_path):
    from tokenscope import cachebust
    path = tmp_path / 'ledger.sqlite3'
    core.connect_writer(path).close()
    with closing(sqlite3.connect(path)) as db:
        db.execute(f'PRAGMA user_version = {core.LEDGER_SCHEMA_VERSION + 1}')
    out = cachebust.forget(tmp_path, path, wait_s=0.2)
    assert out['fingerprint_rows_deleted'] is None
    assert 'upgrade tokenscope' in out['fingerprint_rows_note'] and 'retention' not in out['fingerprint_rows_note']


def test_v3_ledger_gains_the_started_at_index_without_a_version_bump_and_reads_use_it(tmp_path, monkeypatch):
    """A ledger stamped 3 by 0.8.x gets only step 4 (the cache-write split columns), keeps every row, and gains
    requests_started without that index being a step of its own: the window and latest-call reads become index searches, not a scan and a sort."""
    path = tmp_path / 'ledger.sqlite3'
    _old_ledger(path, SCHEMA_FINGERPRINTS_TIMING, time.time())
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA user_version = 3')
    before = _snapshot(path)
    ran = _count_steps(monkeypatch)
    core.connect_writer(path).close()
    assert ran == [4] and _version(path) == 4 == core.LEDGER_SCHEMA_VERSION
    assert _snapshot(path) == before
    with core.reader(path) as db:
        plans = [' '.join(r[-1] for r in db.execute('EXPLAIN QUERY PLAN ' + q)) for q in (
            'SELECT * FROM requests WHERE started_at >= 1100',
            "SELECT * FROM requests WHERE outcome = 'success' AND kind = 'main' AND session_id IS NOT NULL "
            'AND started_at IS NOT NULL ORDER BY started_at DESC LIMIT 1')]
    assert all('USING INDEX requests_started' in p and 'TEMP B-TREE' not in p for p in plans), plans


def test_request_index_is_never_built_past_the_disk_budget_and_is_retried(tmp_path):
    """A ledger the budget cannot admit the index for opens without it (reads scan, rows still land); the next open
    with room builds it."""
    path = tmp_path / 'ledger.sqlite3'
    db = core.connect_writer(path)
    db.execute('DROP INDEX requests_started')
    db.executemany(f"INSERT INTO requests ({', '.join(core.REQUEST_COLUMNS)}) VALUES ({','.join('?' * 21)})",
                   [(f'e{i}', f'r{i}', 'main', 'success', 's', None, None, 'p', 'm', None, None, 1000.0 + i, 1001.0 + i,
                     0, None, None, 1, 1, 1, 0, None) for i in range(4000)])
    db.commit()
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    db.close()
    size = core.ledger_bytes(path)
    with closing(core.connect_writer(path, max_bytes=2 * size + 200 * 1024)) as db:  # room for rows, not the index
        assert not core._has_table(db, 'requests_started')
    assert core.ledger_bytes(path) <= 2 * size + 200 * 1024
    with closing(core.connect_writer(path, max_bytes=64 * 1024**2)) as db:
        assert core._has_table(db, 'requests_started')
