"""SQLite ledger and read-only reporting for the Hermes observer contract."""

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
HOOKS = ('post_api_request', 'api_request_error', 'post_auxiliary_call')
# Ledger schema version, stored as PRAGMA user_version. Every schema change adds a numbered step to UPGRADE_STEPS below
# and bumps this constant (docs/core.md, "Versioning policy"). The numbers follow the shipped history:
#   1  baseline: requests, task_bindings, observer_health
#   2  receipt-time retention: request_receipts, its index, ledger_retention
#   3  cache_fingerprints (with its later columns and expiry index) and request_timing
# A ledger from before versioning reads 0; its real tables decide where it stands (_inferred_version).
LEDGER_SCHEMA_VERSION = 3
# Per-step DDL, frozen once released (see UPGRADE_STEPS); SCHEMA is composed from it, so SCHEMA cannot be edited
# without editing a released step.
SCHEMA_V1 = '''
CREATE TABLE IF NOT EXISTS requests (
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
SCHEMA_V2 = '''CREATE TABLE IF NOT EXISTS request_receipts (event_id TEXT PRIMARY KEY, retain_until REAL NOT NULL);
CREATE INDEX IF NOT EXISTS request_receipts_expiry ON request_receipts(retain_until);
CREATE TABLE IF NOT EXISTS ledger_retention (legacy_retain_until REAL);
'''
SCHEMA = SCHEMA_V1 + SCHEMA_V2
# Keyed hashes of request segments for cache-bust diagnosis (docs/cache-bust.md). Added after 0.2.x; no text.
CACHE_FINGERPRINTS = '''CREATE TABLE IF NOT EXISTS cache_fingerprints (
    session_id TEXT NOT NULL, api_request_id TEXT NOT NULL, started_at REAL, key_id TEXT,
    system_hash TEXT, tools_hash TEXT, history_hash TEXT, history_prefix_hash TEXT,
    message_count INTEGER, prev_message_count INTEGER, tool_count INTEGER, tools_diff TEXT,
    retain_until REAL NOT NULL, prev_api_request_id TEXT, cache_ttl_s INTEGER, cache_ttl_min_s INTEGER,
    PRIMARY KEY (session_id, api_request_id)
)'''
# Columns added after the first pre-release draft of the table; a draft table gains them in place.
FINGERPRINT_ADDED = (('prev_api_request_id', 'TEXT'), ('cache_ttl_s', 'INTEGER'), ('cache_ttl_min_s', 'INTEGER'))
FINGERPRINT_INDEX = 'CREATE INDEX IF NOT EXISTS cache_fingerprints_expiry ON cache_fingerprints(retain_until)'
FINGERPRINT_COLUMNS = ('session_id', 'api_request_id', 'started_at', 'key_id', 'system_hash', 'tools_hash',
                       'history_hash', 'history_prefix_hash', 'message_count', 'prev_message_count', 'tool_count',
                       'tools_diff', 'retain_until', 'prev_api_request_id', 'cache_ttl_s', 'cache_ttl_min_s')
FINGERPRINT_INSERT = (f"INSERT OR REPLACE INTO cache_fingerprints ({', '.join(FINGERPRINT_COLUMNS)}) "
                      f"VALUES ({','.join('?' for _ in FINGERPRINT_COLUMNS)})")
# Stream timing of a main call (docs/latency.md), added in 0.6. A side table rather than new `requests` columns: an
# earlier release inserts positional 21-value rows, so extra columns would break a downgrade. A row exists only when the
# hook carried `first_chunk_at`; NULL there means Hermes reported no first chunk (not streamed), never 0.
REQUEST_TIMING = '''CREATE TABLE IF NOT EXISTS request_timing (
    event_id TEXT PRIMARY KEY, first_chunk_at REAL, finish_reason TEXT
) WITHOUT ROWID'''
# Every report reads a date window (`started_at >= ?`) and the context view reads the latest call (ORDER BY started_at
# DESC LIMIT 1). Without this index each is a scan (and sort) of the whole ledger: 0.22 s for the latest call on a
# 650k-row ledger, under 0.1 ms with it. Cost: about 8.5% more ledger bytes, one B-tree append per row (rows arrive
# in time order) and a one-time build (0.5 s at 650k rows, on the observer's writer thread, never the hook).
# Not a numbered schema step: it changes no row or column, every reader is correct with or without it (SQLite plans
# either way), and a version bump would make an older tokenscope refuse the ledger. It is built only when the disk
# budget admits it (ensure_request_index), so it never pushes a full ledger past TOKENSCOPE_MAX_BYTES.
REQUEST_INDEX = 'CREATE INDEX IF NOT EXISTS requests_started ON requests(started_at)'
REQUEST_INDEX_BYTES_PER_ROW = 48  # measured ~42 (8-byte REAL key + rowid + cell overhead); rounded up


class Request(tuple):
    """A ``requests`` row. ``timing`` is its ``(first_chunk_at, finish_reason)`` for ``request_timing``, or None when
    the hook did not report stream timing (auxiliary and failed calls, or a Hermes without ``first_chunk_at``)."""
    timing = None


class Fingerprint(tuple):
    """A ``cache_fingerprints`` row on its way to the ledger (tells it apart from a ``requests`` row in the queue).

    Defined here, not in ``cachebust``, so the observer imports nothing from the optional feature."""


class FingerprintPurge(tuple):
    """``(key_id,)``: delete every fingerprint row hashed under that key. Queued once by a hook that stopped because
    `cachebust off` (or a new key) made its key stale, so digests it wrote after the CLI's delete do not survive."""


HEALTH_RESERVE = 32 * 1024
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_tokens', 'reasoning_tokens')
COVERAGE_FIELDS = ('with_usage', 'failed', 'auxiliary', 'stream_handoffs')
IDENTIFIER = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:/@+\-]{0,255}', re.ASCII)


def identifier(value):
    if type(value) is str and len(value) <= 256 and '://' not in value and IDENTIFIER.fullmatch(value):
        return value
    return None


def _integer(value):
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _timestamp(value):
    return float(value) if type(value) in (float, int) and 0 <= value < 10**11 and math.isfinite(value) else None


def _usage(value):
    # Hermes delivers canonical buckets, not the wire payload. Do not renormalize by route.
    if type(value) is not dict:
        return (None,) * len(TOKEN_FIELDS)
    uncached, output, read, write, reasoning = (
        _integer(value.get(key)) for key in
        ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens')
    )
    total = _integer(value.get('prompt_tokens'))
    if uncached is not None and read is not None and write is not None:
        computed = uncached + read + write
        if total is not None and total != computed:
            return (None,) * len(TOKEN_FIELDS)
        total = computed
    return total, output, read, write, reasoning


def project(hook, payload):
    """Select and validate metadata before queuing. Never retain hook objects or free text."""
    if hook not in HOOKS:
        raise ValueError('unsupported hook')
    request_id = identifier(payload.get('api_request_id'))
    if request_id is None:
        raise ValueError('missing request identity')
    session, turn, task, provider, model, mode, aux_task = (
        identifier(payload.get(k)) for k in
        ('session_id', 'turn_id', 'task_id', 'provider', 'model', 'api_mode', 'aux_task')
    )
    error = payload.get('error')
    aux = hook == 'post_auxiliary_call'
    failed = hook == 'api_request_error' or (aux and error is not None)
    error_type = identifier(payload.get('error_type')) if failed else None
    if hook == 'api_request_error' and type(error) is dict:
        error_type = identifier(error.get('type'))
    started = _timestamp(payload.get('started_at'))
    ended = _timestamp(payload.get('ended_at'))
    retry = _integer(payload.get('retry_count'))
    # Main retries share a logical ID and start time. Only their error completions
    # carry an attempt timestamp; aux starts are per attempt, including fallbacks.
    key = [hook, session, request_id, started]
    if aux:
        key.append(retry)
    elif failed:
        key.extend((ended, retry))
    event_id = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    status = _integer(payload.get('status_code')) if failed else None
    if status is not None and not 100 <= status <= 599:
        status = None
    outcome = ('failed' if failed else 'stream_handoff' if aux and payload.get('streaming') is True else 'success')
    row = Request((event_id, request_id, 'auxiliary' if aux else 'main', outcome,
                   session, turn, task, provider, model, mode, aux_task if aux else None, started, ended, retry,
                   error_type, status, *_usage(payload.get('usage'))))
    if hook == 'post_api_request' and 'first_chunk_at' in payload:  # absent key = timing not reported (unknown)
        first = payload['first_chunk_at']
        ts = None if first is None else _timestamp(first)
        # None = Hermes saw no first chunk (not streamed); an unparseable value records nothing, so it reads as
        # 'not recorded' rather than asserting 'not streamed' from garbage
        if first is None or ts is not None:
            row.timing = (ts, identifier(payload.get('finish_reason')))
    return row


def runtime_setting(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = None
    if value is None or not minimum <= value <= maximum:
        raise ValueError(f'{name} must be an integer between {minimum} and {maximum}')
    return value


def max_ledger_bytes():
    return runtime_setting('TOKENSCOPE_MAX_BYTES', 64 * 1024**2, 256 * 1024, 1024**4)


def retention_window():
    return runtime_setting('TOKENSCOPE_RETENTION_SECONDS', 7 * 86400, 1, 3650 * 86400)


class LedgerFull(sqlite3.DatabaseError):
    """A write was refused by the ledger's disk admission policy."""


class LedgerTooNew(sqlite3.DatabaseError):
    """The ledger was written by a newer tokenscope (its ``PRAGMA user_version`` is above ours). A subclass of
    ``sqlite3.DatabaseError`` so every writer path that already survives an unwritable ledger survives this too."""


_newer_warned = False


def _refuse_newer(path, version):
    # Once per process: the hook retries on every event, and a warning per call would flood the Hermes log.
    global _newer_warned
    if not _newer_warned:
        _newer_warned = True
        logger.warning('TokenScope ledger %s was written by a newer tokenscope (schema %d, this version supports up to '
                       '%d) and will not write to it. Upgrade tokenscope.', path, version, LEDGER_SCHEMA_VERSION)
    raise LedgerTooNew(f'ledger schema {version} is newer than supported {LEDGER_SCHEMA_VERSION}')


def ledger_bytes(db_path):
    path = Path(db_path)
    total = 0
    for sibling in path.parent.iterdir():
        if sibling.name == path.name or sibling.name.startswith((path.name + '-', path.name + '.')):
            try:
                total += sibling.stat().st_size
            except FileNotFoundError:
                pass  # SQLite can unlink a sidecar when its last connection closes.
    return total


def admit(db, path, max_bytes, *, reserve=0):
    # With cache spill disabled, no dirty pages have reached the WAL. Budget for
    # every page being dirty, plus checkpoint growth, commit padding and WAL index.
    pages = db.execute('PRAGMA page_count').fetchone()[0]
    page_size = db.execute('PRAGMA page_size').fetchone()[0]
    growth = max(0, pages * page_size - Path(path).stat().st_size)
    overhead = 96 * 1024 + (pages // 4096) * 32768
    if ledger_bytes(path) + growth + pages * (page_size + 24) + overhead + reserve > max_bytes:
        raise LedgerFull('TokenScope ledger disk budget exhausted')


@contextmanager
def writer_transaction(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        yield


def _has_table(db, name):
    return db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (name,)).fetchone() is not None


def _ledger_version(db):
    return db.execute('PRAGMA user_version').fetchone()[0]


def _additive_schema_current(db):
    if not _has_table(db, 'cache_fingerprints') or not _has_table(db, 'cache_fingerprints_expiry'):
        return False
    columns = {r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')}
    return all(name in columns for name, _ in FINGERPRINT_ADDED) and _has_table(db, 'request_timing')


WRITER_TIMEOUT = 0.05  # seconds a writer waits for a busy ledger: short, so a hot path never stalls; `ingest` raises it


def _switch_to_wal(db):
    """SQLite does not call the busy handler for a journal-mode change, so two writers opening a brand-new ledger
    at once would fail one of them at once, whatever the timeout. Wait it out here, for the same WRITER_TIMEOUT."""
    deadline = time.monotonic() + WRITER_TIMEOUT
    while True:
        try:
            return db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        except sqlite3.OperationalError as error:
            if not _busy_error(error) or time.monotonic() >= deadline:
                raise
            time.sleep(0.005)


def connect_writer(db_path, *, max_bytes=None, retention_seconds=None):
    max_bytes = max_ledger_bytes() if max_bytes is None else max_bytes
    retention_seconds = retention_window() if retention_seconds is None else retention_seconds
    path = Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() and ledger_bytes(path) + 256 * 1024 > max_bytes:
        raise LedgerFull('TokenScope ledger disk budget exhausted')
    db = sqlite3.connect(path, timeout=WRITER_TIMEOUT)
    try:
        # First, before any pragma or write that could touch a ledger from a newer tokenscope.
        if (version := _ledger_version(db)) > LEDGER_SCHEMA_VERSION:
            _refuse_newer(path, version)
        mode = db.execute('PRAGMA journal_mode').fetchone()[0]
        if mode != 'wal':
            if ledger_bytes(path) + 256 * 1024 > max_bytes:
                raise LedgerFull('TokenScope ledger disk budget exhausted')
            if _switch_to_wal(db) != 'wal':
                raise sqlite3.OperationalError('TokenScope ledger requires WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('PRAGMA cache_spill=OFF')
        db.execute('PRAGMA temp_store=MEMORY')
        _upgrade(db, RETENTION_VERSION, retention_seconds, lambda: admit(db, path, max_bytes))
        try:
            # Deliberately not gated by admit(): the table, its index and the added columns take a few pages. Gating
            # them would make a ledger already at its budget fail to open, so housekeeping could never prune it back
            # under budget and every later request row would be lost, with the feature on or off.
            _upgrade(db, LEDGER_SCHEMA_VERSION, retention_seconds)
        except LedgerTooNew:
            raise
        except sqlite3.Error as error:
            if _busy_error(error):
                raise  # another writer: the caller retries the open, as for any busy write
            # A full disk or an I/O error: the transaction rolled back, so the ledger is exactly as it was. Open
            # it without the table, as before it existed: request rows still land, housekeeping skips the table
            # (maintain() checks for it), a fingerprint write fails into its own counters, and the next open
            # tries again.
        ensure_request_index(db, path, max_bytes)
        return db
    except BaseException:
        db.close()
        raise


def ensure_request_index(db, path, max_bytes):
    """Build requests_started if it is missing and the disk budget admits it. Fail soft: a busy, full or failing
    ledger is left without it (reads scan, as before it existed) and the next writer open tries again."""
    try:
        if _has_table(db, 'requests_started'):
            return True
        rows = db.execute('SELECT count(*) FROM requests').fetchone()[0]
        with writer_transaction(db):
            admit(db, path, max_bytes, reserve=rows * REQUEST_INDEX_BYTES_PER_ROW)
            db.execute(REQUEST_INDEX)
        return True
    except (sqlite3.Error, OSError):  # LedgerFull is an sqlite3.DatabaseError; admit() stats the file
        return False


def _busy_error(error):
    return (getattr(error, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _migrate_fingerprints(db):
    db.execute(CACHE_FINGERPRINTS)
    columns = {r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')}
    for name, kind in FINGERPRINT_ADDED:
        if name not in columns:
            db.execute(f'ALTER TABLE cache_fingerprints ADD COLUMN {name} {kind}')
    db.execute(FINGERPRINT_INDEX)
    db.execute(REQUEST_TIMING)  # the 0.6 timing table rides the same additive, un-admitted migration


RETENTION_VERSION = 2


def _step_baseline(db, retention_seconds):
    for statement in SCHEMA_V1.strip().split(';')[:-1]:
        db.execute(statement)


def _step_retention(db, retention_seconds):
    for statement in SCHEMA_V2.strip().split(';')[:-1]:
        db.execute(statement)
    # Rows an older ledger already holds have no receipt time: they get one full window from this upgrade.
    db.execute('''INSERT INTO ledger_retention
        SELECT CASE WHEN EXISTS (SELECT 1 FROM requests) THEN ? END''', (time.time() + retention_seconds,))


def _step_fingerprints(db, retention_seconds):
    _migrate_fingerprints(db)  # looked up at call time, so a test can swap it


# Ordered and idempotent: each step is safe to run on a ledger that already has its tables. Never edit a released
# step or its DDL constant: add a new numbered step instead, or ledgers upgraded earlier and later will differ.
UPGRADE_STEPS = ((1, _step_baseline), (2, _step_retention), (3, _step_fingerprints))


def _inferred_version(db):
    """Where a ledger with no stamp (user_version 0) really stands, judged by what it contains."""
    if not _has_table(db, 'requests'):
        return 0  # empty file: a new ledger
    if not _has_table(db, 'ledger_retention'):
        return 1
    return 3 if _additive_schema_current(db) else 2


def _upgrade(db, target, retention_seconds, after=None):
    """Run the steps above the ledger's version up to ``target`` and stamp it, in one write transaction.

    The version is read again once the write lock is held, so a second process that opened the same ledger meanwhile
    finds it done and runs nothing: no step is applied twice and a crash leaves either all of it or none. An
    unversioned ledger gets only the steps its tables lack. ``after`` runs inside the transaction once a step ran."""
    if _ledger_version(db) >= target:
        return
    with writer_transaction(db):
        have = _ledger_version(db) or _inferred_version(db)
        if have > LEDGER_SCHEMA_VERSION:
            _refuse_newer(db.execute('PRAGMA database_list').fetchone()[2], have)
        pending = [(version, step) for version, step in UPGRADE_STEPS if have < version <= target]
        for _, step in pending:
            step(db, retention_seconds)
        if pending and after is not None:
            after()
        stamp = max(have, target)
        if stamp != _ledger_version(db):
            db.execute(f'PRAGMA user_version = {stamp}')


def sweep_timing(db):
    """Delete timing rows whose request is gone: an earlier release, run after a downgrade, prunes requests without
    knowing this table. An anti-join over the table, so the observer runs it once per connection from housekeeping,
    never on open or per event. Return how many."""
    if not _has_table(db, 'request_timing'):
        return 0
    return db.execute('''DELETE FROM request_timing WHERE NOT EXISTS
        (SELECT 1 FROM requests r WHERE r.event_id = request_timing.event_id)''').rowcount


def insert_fingerprint(db, row):
    db.execute(FINGERPRINT_INSERT, row)


def purge_fingerprints(db, key_id):
    """Delete the rows hashed under ``key_id``; return how many. A ledger without the table has none."""
    if not _has_table(db, 'cache_fingerprints'):
        return 0
    return db.execute('DELETE FROM cache_fingerprints WHERE key_id = ?', (key_id,)).rowcount


def insert(db, row, retention_seconds):
    placeholders = ','.join('?' for _ in row)
    if not db.execute(f'INSERT INTO requests VALUES ({placeholders}) ON CONFLICT(event_id) DO NOTHING', row).rowcount:
        return False
    db.execute('INSERT INTO request_receipts VALUES (?, ?)', (row[0], time.time() + retention_seconds))
    timing = getattr(row, 'timing', None)
    if timing is not None and _has_table(db, 'request_timing'):  # absent only if this open's migration failed
        db.execute('INSERT OR REPLACE INTO request_timing VALUES (?, ?, ?)', (row[0], *timing))
    return True


def add_health(db, counts):
    db.executemany('''INSERT INTO observer_health VALUES (?, ?)
        ON CONFLICT(name) DO UPDATE SET count = count + excluded.count''', counts.items())


# Expired rows pruned per housekeeping pass, so one pass holds the write lock only briefly.
PRUNE_BATCH = 32


def maintain(db, path, max_bytes):
    """Checkpoint and prune one bounded batch of expired rows.

    Return True when more housekeeping is due soon: rows were pruned (more may have expired), or a
    reader kept the checkpoint from truncating a WAL large enough to matter to the disk budget (over an
    eighth of it). A small pinned WAL is left to the idle cadence, so a long-lived reader cannot keep
    the observer taking the write lock every second.
    """
    def wal_pressing(result):
        # The disk budget counts the WAL file, which a partial checkpoint does not shrink, so measure the
        # file rather than the frames in the current log.
        if not result[0]:
            return False
        try:
            return os.path.getsize(f'{path}-wal') > max_bytes // 8
        except OSError:
            return False

    blocked = wal_pressing(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
    now = time.time()
    with writer_transaction(db):
        ids = db.execute('''SELECT event_id FROM request_receipts WHERE retain_until < ?
                            ORDER BY retain_until LIMIT ?''', (now, PRUNE_BATCH)).fetchall()
        # A ledger whose retention row is missing (written by an older `tokenscope demo`) has no legacy deadline.
        row = db.execute('SELECT legacy_retain_until FROM ledger_retention').fetchone()
        legacy = row[0] if row else None
        if not ids and legacy is not None and legacy < now:
            ids = db.execute('''SELECT r.event_id FROM requests r WHERE NOT EXISTS
                (SELECT 1 FROM request_receipts a WHERE a.event_id = r.event_id) LIMIT ?''', (PRUNE_BATCH,)).fetchall()
            if not ids:
                db.execute('UPDATE ledger_retention SET legacy_retain_until = NULL')
                admit(db, path, max_bytes)
        stale = 0
        if _has_table(db, 'cache_fingerprints'):  # always true after connect_writer; cheap insurance
            stale = db.execute('''DELETE FROM cache_fingerprints WHERE rowid IN
                (SELECT rowid FROM cache_fingerprints WHERE retain_until < ? LIMIT 64)''', (now,)).rowcount
        if ids:
            db.executemany('DELETE FROM requests WHERE event_id = ?', ids)
            db.executemany('DELETE FROM request_receipts WHERE event_id = ?', ids)
            if _has_table(db, 'request_timing'):
                db.executemany('DELETE FROM request_timing WHERE event_id = ?', ids)
            add_health(db, {'pruned': len(ids)})
            admit(db, path, max_bytes)
    if ids:
        blocked = wal_pressing(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())
    return bool(ids or blocked or stale > 0)


def record(db_path, hook, payload):
    """Synchronously insert one Hermes completion (mainly for import/tests)."""
    row = project(hook, payload)
    path = Path(db_path).resolve()
    max_bytes = max_ledger_bytes()
    retention_seconds = retention_window()
    with closing(connect_writer(path, max_bytes=max_bytes, retention_seconds=retention_seconds)) as db, writer_transaction(db):
        saved = insert(db, row, retention_seconds)
        if saved:
            admit(db, path, max_bytes, reserve=HEALTH_RESERVE)
        return saved


def bind_task(db_path, hermes_task_id, task_id):
    """Explicitly attribute past and future requests under a Hermes task ID."""
    if (identifier(hermes_task_id) is None or identifier(task_id) is None
            or task_id.startswith(('hermes:', 'turn:', 'session:'))):
        raise ValueError('invalid task identifier')
    path = Path(db_path).resolve()
    max_bytes = max_ledger_bytes()
    with closing(connect_writer(path, max_bytes=max_bytes)) as db, writer_transaction(db):
        db.execute('''INSERT INTO task_bindings VALUES (?, ?)
                      ON CONFLICT(hermes_task_id) DO UPDATE SET task_id = excluded.task_id''',
                   (hermes_task_id, task_id))
        admit(db, path, max_bytes, reserve=HEALTH_RESERVE)


@contextmanager
def reader(db_path):
    path = Path(db_path).resolve()
    if not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        yield db


ATTRIBUTED = '''
WITH attributed AS (
    SELECT r.*, CASE WHEN b.task_id IS NOT NULL THEN 'explicit'
                     WHEN coalesce(r.hermes_task_id, r.turn_id, r.session_id) IS NOT NULL THEN 'inferred'
                     ELSE 'unallocated' END AS attribution,
           CASE WHEN b.task_id IS NOT NULL THEN b.task_id
                WHEN r.hermes_task_id IS NOT NULL THEN 'hermes:' || r.hermes_task_id
                WHEN r.turn_id IS NOT NULL THEN 'turn:' || r.turn_id
                WHEN r.session_id IS NOT NULL THEN 'session:' || r.session_id END AS task_id
    FROM requests r LEFT JOIN task_bindings b ON r.hermes_task_id = b.hermes_task_id
)
'''
USAGE_PRESENT = ' OR '.join(f'{field} IS NOT NULL' for field in TOKEN_FIELDS)
TOTALS = ', '.join(['count(*) AS requests', *(f'sum({k}) AS {k}' for k in TOKEN_FIELDS),
                    *(f'count({k}) AS {k}_reported' for k in TOKEN_FIELDS),
                    f'count(CASE WHEN {USAGE_PRESENT} THEN 1 END) AS with_usage',
                    'count(CASE WHEN outcome = \'failed\' THEN 1 END) AS failed',
                    'count(CASE WHEN kind = \'auxiliary\' THEN 1 END) AS auxiliary',
                    'count(CASE WHEN outcome = \'stream_handoff\' THEN 1 END) AS stream_handoffs'])


def _with_field_coverage(row):
    data = dict(row)
    data['field_coverage'] = {key: data.pop(f'{key}_reported') for key in TOKEN_FIELDS}
    return data


def summary(db_path):
    """Return observed totals, attributed task totals and partial-coverage diagnostics."""
    with reader(db_path) as db:
        if db is None:
            totals = {**dict.fromkeys(('requests', *COVERAGE_FIELDS), 0), **dict.fromkeys(TOKEN_FIELDS),
                      'field_coverage': dict.fromkeys(TOKEN_FIELDS, 0)}
            tasks = []
        else:
            totals = _with_field_coverage(db.execute(f'SELECT {TOTALS} FROM requests').fetchone())
            tasks = [_with_field_coverage(row) for row in db.execute(ATTRIBUTED + f'''
                SELECT task_id, attribution, {TOTALS} FROM attributed
                GROUP BY attribution, task_id ORDER BY attribution, task_id''')]
    coverage = {key: totals.pop(key) for key in COVERAGE_FIELDS}
    coverage['without_usage'] = totals['requests'] - coverage['with_usage']
    coverage['scope'] = 'observed_hermes_request_events'
    coverage['account_complete'] = False
    coverage['attribution'] = dict.fromkeys(('explicit', 'inferred', 'unallocated'), 0)
    for task in tasks:
        coverage['attribution'][task['attribution']] += task['requests']
    return {**totals, 'tasks': tasks, 'coverage': coverage,
            'account': dict.fromkeys(('identity', 'plan', 'quota_remaining', 'actual_cost'))}


def inspect_task(db_path, task_id):
    """Read metadata for a task (None selects the unallocated bucket)."""
    with reader(db_path) as db:
        return [] if db is None else [dict(row) for row in db.execute(ATTRIBUTED + '''
            SELECT * FROM attributed WHERE task_id IS ? ORDER BY started_at, ended_at, event_id''', (task_id,))]
