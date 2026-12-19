"""Bounded, fail-open worker for projected Hermes metadata.

Several writers can share one ledger: a gateway and a CLI on the same profile, or an old and a new plugin
instance while a reload hands over (the old one is closed through ``ctx.on_unload``). SQLite's write lock
serialises them and the event-id primary key makes replays idempotent. The worker runs off the agent's
thread, so it can wait for the lock. Health counters stay in memory until they can be written, and a busy
ledger is counted as an error only when a row is actually lost.
"""

import logging
import queue
import sqlite3
import threading
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

# Nothing from the optional cache-bust module: an error there must not stop request rows being recorded.
from .core import (HEALTH_RESERVE, Fingerprint, FingerprintPurge, LedgerFull, LedgerTooNew, add_health, admit,
                   connect_writer, error_text, insert, insert_fingerprint, maintain, max_ledger_bytes, project,
                   purge_fingerprints, retention_window, runtime_setting, set_meta, sweep_timing, writer_transaction)

logger = logging.getLogger(__name__)

# Housekeeping (checkpoint, expiry) runs each second while there is work for it, otherwise once a minute,
# so an idle observer does not take the ledger's write lock every second.
MAINTAIN_BUSY_S = 1.0
MAINTAIN_IDLE_S = 60.0
# At shutdown, wait at most this long for another writer to release the lock so the health counters
# (including `dropped`) are saved rather than discarded. Always within the close() timeout.
FINAL_FLUSH_S = 2.0
# An optional fingerprint is queued only while the queue is under this fraction full (so fingerprints use at most
# half the queue), written in one attempt with no busy retries (so it never slows the drain of request rows), and
# only while it leaves this share of the disk budget free.
FINGERPRINT_QUEUE_SHARE = 0.5
PURGE_TRIES = 3  # a stale key's purge is queued again after a failure, at most this many times in all
PURGE_RETRY_S = 5.0  # and not sooner than this after it failed (the `off` that caused it may still hold the ledger)
FINGERPRINT_DISK_HEADROOM = 0.1


def _busy(error):
    code = getattr(error, 'sqlite_errorcode', 0) & 255
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class Observer:
    def __init__(self, db_path, capacity=None):
        if capacity is not None and capacity < 1:
            raise ValueError('capacity must be positive')
        self.db_path = db_path
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._counts = Counter({'worker_starts': 1})
        self._errors = {}  # meta name -> last error text, saved to ledger_meta with the next successful write
        self._db = None
        self._warned = False
        self._too_new = False
        self._thread = None
        self._wrote = False
        self._flush_deadline = None  # set by close(); None means FINAL_FLUSH_S from the end of the drain
        self._last_busy_s = 0.0  # duration of the last flush attempt if it found the ledger busy, else 0
        self._fingerprinter = None  # set by fingerprint_callback; the writer re-checks its key while idle
        self._purge_queued = False
        self._purge_failures = 0
        self._purge_retry_at = 0.0
        self._swept = True  # set False on each new writer connection; the timing sweep then runs once
        self._purged = set()  # writer thread only: key ids purged, so a fingerprint queued after its purge is dropped
        try:
            self.queue = queue.Queue(maxsize=capacity or runtime_setting('TOKENSCOPE_QUEUE_CAPACITY', 512, 1, 8192))
            self._max_bytes = max_ledger_bytes()
            self._retention = retention_window()
            self._retries = runtime_setting('TOKENSCOPE_WRITE_RETRIES', 3, 0, 5)
        except ValueError as error:
            logger.warning('TokenScope observer disabled: %s', error)
            self._stop.set()
        else:
            self._thread = threading.Thread(target=self._run, name='tokenscope-writer', daemon=True)
            self._thread.start()

    def callback(self, hook):
        def observe(**payload):
            if self._stop.is_set():
                return
            try:
                row = project(hook, payload)
            except ValueError:
                with self._lock:
                    self._counts['invalid'] += 1
                return
            with self._lock:
                if self._stop.is_set():
                    return
                try:
                    self.queue.put_nowait(row)
                except queue.Full:
                    self._counts['dropped'] += 1
        return observe

    def fingerprint_callback(self, fingerprinter):
        """The pre_api_request callback. It hashes on the calling thread (measured in docs/cache-bust.md)
        so a message Hermes mutates later cannot change what was hashed. The write is queued only while the queue
        is less than half full, and its failures use ``fingerprint_*`` counters, never the request ones.

        ``fingerprinter.active()`` (rate-limited stat of the key and settings files) turns the hook into a no-op for
        the rest of the process once `cachebust off` or a new key makes it stale; the first time, one purge of the
        rows written under the stale key is queued."""
        self._fingerprinter = fingerprinter

        def observe(**payload):
            if self._stop.is_set() or not self._fingerprints_live(fingerprinter):
                return
            try:
                row = fingerprinter.row(payload)
                if row is None:
                    raise ValueError
            except Exception:  # never raise into the agent
                with self._lock:
                    self._counts['fingerprint_invalid'] += 1
                return
            with self._lock:
                if self._stop.is_set() or fingerprinter.stopped:  # another thread stopped it while this one hashed
                    return
                if self.queue.qsize() >= self.queue.maxsize * FINGERPRINT_QUEUE_SHARE:
                    self._counts['fingerprint_dropped'] += 1
                    return
                try:
                    self.queue.put_nowait(row)
                except queue.Full:
                    self._counts['fingerprint_dropped'] += 1
        return observe

    def _fingerprints_live(self, fingerprinter):
        if fingerprinter.active():
            return True
        with self._lock:
            if (fingerprinter.purge_stale and not self._purge_queued and not self._stop.is_set()
                    and time.monotonic() >= self._purge_retry_at):
                try:
                    self.queue.put_nowait(FingerprintPurge((fingerprinter.key_id,)))
                    self._purge_queued = True
                except queue.Full:
                    pass  # tried again on the next call or housekeeping pass
        return False

    def close(self, timeout=3):
        """Stop accepting work and give the worker a bounded time to drain."""
        # The margin covers the one write attempt still in flight at the deadline and timer granularity.
        with self._lock:
            if not self._stop.is_set() and timeout is not None:
                self._flush_deadline = time.monotonic() + max(0.0, min(FINAL_FLUSH_S, timeout - 0.5))
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        if self._thread is not None and self._thread.is_alive():
            logger.warning('TokenScope observer shutdown timed out; queued metadata may be lost')
            return False
        return True

    def _write(self, row):
        with self._lock:
            pending = self._counts.copy()
            errors = dict(self._errors)
        if self._db is None:
            self.db_path = Path(self.db_path).resolve()
            self._db = connect_writer(self.db_path, max_bytes=self._max_bytes, retention_seconds=self._retention)
            self._swept = False
        fingerprint, purge = type(row) is Fingerprint, type(row) is FingerprintPurge
        if purge:
            # A privacy delete: no disk admission (it only frees pages) and no counters in the same transaction.
            self._purged.add(row[0])
            with writer_transaction(self._db):
                purge_fingerprints(self._db, row[0])
            with suppress(sqlite3.Error):
                self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            return
        if fingerprint and row[3] in self._purged:
            return  # hashed under a key that `cachebust off` deleted (a set lookup, so it costs nothing)
        with writer_transaction(self._db):
            if fingerprint:
                insert_fingerprint(self._db, row)
            elif row is not None and not insert(self._db, row, self._retention):
                with self._lock:
                    self._counts['duplicates'] += 1
                return
            if pending:
                add_health(self._db, pending)
                set_meta(self._db, errors)
            reserve = 0 if row is None else HEALTH_RESERVE
            if fingerprint:
                reserve += int(self._max_bytes * FINGERPRINT_DISK_HEADROOM)
            admit(self._db, self.db_path, self._max_bytes, reserve=reserve)
        with self._lock:
            self._counts.subtract(pending)
            self._counts = +self._counts
            for name, text in errors.items():
                if self._errors.get(name) == text:
                    del self._errors[name]
        self._wrote = self._wrote or (row is not None and not fingerprint)
        self._warned = False
        self._last_busy_s = 0.0  # the ledger accepted a write, so an earlier busy flush no longer predicts one

    def _persist(self, row=None):
        """Write one row, or only the pending health counters when ``row`` is None.

        A busy ledger is retried with backoff; a row counts as lost only once every retry has failed.
        Counters stay in memory when a write fails, so a busy counters-only flush is simply deferred to
        the next one: it loses nothing and is not an error. Return False only for that deferral.
        """
        # One attempt for a fingerprint: busy retries sleep on the writer thread, and request rows queued behind
        # an optional diagnostic must not wait for it.
        attempts = 1 if row is None or type(row) is Fingerprint else self._retries + 1
        # A fingerprint's failures are counted apart, so request coverage and the pilot's rollback counters
        # (dropped, write_errors, ...) only ever describe request rows.
        tag = 'fingerprint_' if type(row) in (Fingerprint, FingerprintPurge) else ''
        purge = type(row) is FingerprintPurge
        if self._too_new:
            return True  # connect_writer refused (and warned once); nothing can be recorded or counted
        for attempt in range(attempts):
            try:
                self._write(row)
                return True
            except LedgerTooNew:
                self._too_new = True  # the ledger changes only when tokenscope is upgraded, which restarts Hermes
                return True
            except (OSError, sqlite3.Error) as error:
                busy = _busy(error)
                if busy and row is None:
                    return False
                if busy and attempt + 1 < attempts:
                    with self._lock:
                        self._counts[tag + 'retried'] += 1
                    time.sleep(min(0.025 * 2**attempt, 0.1))
                    continue
                disk = isinstance(error, LedgerFull)
                if not busy and not disk and self._db is not None:
                    self._db.close()
                    self._db = None
                if purge:
                    with self._lock:
                        self._counts['fingerprint_purge_errors'] += 1
                        self._purge_failures += 1
                        # Queued again by the next model call or housekeeping pass; after that the rows expire with
                        # retention (or go with the next `cachebust off`).
                        self._purge_queued = self._purge_failures >= PURGE_TRIES
                        self._purge_retry_at = time.monotonic() + PURGE_RETRY_S
                    return True
                with self._lock:
                    if row is not None:
                        if not tag:
                            self._errors['last_write_error'] = error_text(error)
                        self._counts[tag + 'dropped'] += 1
                        self._counts[tag + ('disk_dropped' if disk else 'retry_exhausted' if busy else 'permanent')] += 1
                    if not disk and (row is not None or not self._warned):
                        self._counts[tag + 'write_errors'] += 1
                if tag and (disk or busy):
                    return True  # a diagnostic's headroom or its single attempt; request rows are unaffected
                if not self._warned:
                    logger.warning('TokenScope ledger %s; metadata may be lost',
                                   'disk budget exhausted' if disk else 'busy' if busy else 'unavailable')
                self._warned = True
                return True

    def _maintain(self):
        """Run housekeeping; return True if more is likely due soon."""
        if self._db is None:
            return False
        wrote, self._wrote = self._wrote, False
        if not self._swept:  # once per connection: timing rows an older release orphaned. Best effort and tried
            self._swept = True  # once, so a failing sweep can never hold back pruning or the size cap below
            with suppress(OSError, sqlite3.Error):
                with writer_transaction(self._db):
                    sweep_timing(self._db)
        try:
            return maintain(self._db, self.db_path, self._max_bytes) or wrote
        except (OSError, sqlite3.Error) as error:
            with self._lock:
                # Another writer holding the lock only postpones housekeeping; nothing is lost.
                self._counts['maintenance_deferred' if _busy(error) else 'maintenance_errors'] += 1
                if not _busy(error):
                    self._errors['last_maintenance_error'] = error_text(error)
            return True

    def _flush_health(self, until=None, *, warn=True):
        """Save pending counters. With ``until`` (shutdown), keep retrying a busy ledger until then.

        Return False only when shutdown stopped at the deadline or on a busy ledger. Other write failures are
        counted and logged by ``_persist`` and return True.
        """
        # The slowest busy attempt predicts how long the next one takes. Seed it with the previous attempt
        # only if that one was busy: any successful flush resets it, so an old slow write cannot block shutdown.
        slowest = self._last_busy_s or None
        attempted = False
        while True:
            with self._lock:
                if not self._counts:
                    return True
            # Do not start an attempt that would likely end past the deadline: on a slow host it would overrun close().
            if until is not None and time.monotonic() + (slowest or 0.0) >= until:
                (logger.warning if warn else logger.debug)(
                    'TokenScope %s; health counters not saved',
                    'ledger busy at shutdown' if attempted else 'shutdown deadline reached')
                return False
            began = time.monotonic()
            attempted = True
            saved = self._persist()
            self._last_busy_s = 0.0 if saved else time.monotonic() - began
            if saved or until is None:
                return True
            slowest = max(slowest or 0.0, self._last_busy_s)
            time.sleep(0.05)

    def _run(self):
        next_maintenance = time.monotonic()
        try:
            while not self._stop.is_set() or not self.queue.empty():
                try:
                    row = self.queue.get(timeout=0.2)
                except queue.Empty:
                    if not self._stop.is_set():  # once stopping, the deadline-bounded flush below takes over
                        self._flush_health()
                else:
                    try:
                        self._persist(row)
                    finally:
                        self.queue.task_done()
                now = time.monotonic()
                if self._db is not None and now >= next_maintenance and not self._stop.is_set():
                    due_soon = self._maintain()
                    if self._fingerprinter is not None and not self._stop.is_set():
                        self._fingerprints_live(self._fingerprinter)  # notices `cachebust off` with no model calls
                    if not self._stop.is_set():  # close() may have landed during housekeeping
                        self._flush_health()
                    next_maintenance = time.monotonic() + (MAINTAIN_BUSY_S if due_soon else MAINTAIN_IDLE_S)
                elif self._wrote:
                    next_maintenance = min(next_maintenance, now + MAINTAIN_BUSY_S)
            # While stopping, the loop above only drains rows (admit still enforces the disk budget on each).
            # Counters come first, then housekeeping if time is left, then whatever housekeeping counted.
            # This also opens/migrates the ledger if close raced startup and no callback was received.
            until = self._flush_deadline if self._flush_deadline is not None else time.monotonic() + FINAL_FLUSH_S
            began = time.monotonic()
            if not self._flush_health(until=until):
                return  # the deadline came first; do not spend more of close()'s time
            # Housekeeping is optional at shutdown: run it only with clear room left, judged by how long the
            # flush just took (housekeeping does a checkpoint and a transaction, so allow twice that).
            if time.monotonic() + max(2 * (time.monotonic() - began), 0.1) < until:
                self._maintain()
                self._flush_health(until=until, warn=False)  # only housekeeping's own counters can be lost here
        finally:
            if self._db is not None:
                self._db.close()
