"""Cache-bust diagnosis: keyed hashes of each request's segments, and read-side attribution.

The hook side (``Fingerprinter``) turns a ``pre_api_request`` payload into one row of keyed hashes. It keeps no
text: the system prompt, tool schemas and messages are hashed with HMAC-SHA256 under a per-ledger random key and
dropped. Only tool names (never schemas) leave the payload, as an added/removed diff. The read side (``report``)
compares consecutive calls of a session and names a segment only when the hashes prove it changed.
Contract: docs/cache-bust.md.
"""

import hmac
import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing, suppress
from pathlib import Path

from .core import (Fingerprint, LedgerTooNew, _has_table, connect_writer, identifier, reader,
                   writer_transaction)

TOO_NEW = 'ledger written by a newer tokenscope'

KEY_FILE, SETTINGS, STATUS = 'cachebust.key', 'cachebust-settings.json', 'cachebust-status.json'
KEY_BYTES = 32
CAUSES = ('system_prompt', 'tool_set', 'history_rewrite', 'idle_ttl', 'unknown')
TTL_S = 300  # Anthropic's default prompt-cache lifetime; the same boundary as diagnose.GAP_BUCKETS[0]
MARKER_TTL_S = {None: 300, '5m': 300, '1h': 3600}  # Anthropic cache_control `ttl` values Hermes sends
MIN_LOST = 1024  # tokens of previously cached prefix that must go unread before a call counts as a bust
MAX_NAMES = 50
# Above this many serialised bytes the history is not hashed: its hashes stay NULL, so it is never blamed. Measured
# in docs/cache-bust.md (serialising and hashing cost about 3.5 ms per MiB), it bounds the hook on a history that
# carries images or attachments.
MAX_HISTORY_BYTES = 2 * 1024**2
# Bump whenever canonicalisation or hashing changes: it is folded into the key id, so rows hashed under an older
# scheme carry a different key id and are never compared with new ones (they read as `unknown`).
HASH_SCHEME = b'v2'
# How often a running hook re-checks (os.stat) the key and settings files, so `cachebust off` stops it mid-run.
CHECK_INTERVAL_S = 5.0


# ---- key, settings and status files (beside the ledger, never in it) ----

def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def key_id(key, scheme=None):
    return hmac.digest(key, b'key-id:' + (HASH_SCHEME if scheme is None else scheme), 'sha256')[:4].hex()


def load_key(data_dir, create=True):
    """Per-ledger random key, in a file beside the ledger so an exported ledger alone cannot confirm a guess.

    The key is written to a temporary file and hard-linked into place, so the final name only ever holds a whole
    key and two starts racing to create it agree on one. A file of the wrong length (a crash under an earlier
    build) is re-read briefly, then moved aside to ``cachebust.key.invalid`` and replaced.

    That recovery has one race: two starts that both read the short file can both move it aside, so the second
    moves aside the key the first just placed and links its own. The first then holds a key that is not on disk.
    Its ``Fingerprinter`` reads the file back at construction and on every check (``CHECK_INTERVAL_S``), sees a
    different key id and stops, so only the key on disk is ever used for stored rows.
    """
    path = Path(data_dir) / KEY_FILE
    for _ in range(3):
        key = _read(path)
        if key is None or len(key) == KEY_BYTES:
            break
        time.sleep(0.05)
    if key is not None and len(key) == KEY_BYTES:
        return key
    if not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    if key is not None:
        again = _read(path)
        if again is not None and len(again) == KEY_BYTES:
            return again
        with suppress(OSError):
            os.replace(path, path.with_name(KEY_FILE + '.invalid'))
    new = os.urandom(KEY_BYTES)
    tmp = path.with_name(f'{KEY_FILE}.{os.getpid()}.{os.urandom(4).hex()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # atomic, and never replaces a key another start already placed
        except FileExistsError:
            return load_key(data_dir, create=False)
        except OSError:  # no hard links on this filesystem: replace, but only while there is still no key
            if path.exists():
                return load_key(data_dir, create=False)
            os.replace(tmp, path)
        return new
    finally:
        with suppress(OSError):
            tmp.unlink()


def enabled(data_dir):
    return _settings_state(data_dir) is True


def _settings_state(data_dir):
    """True or False as the settings file says (a missing file is False), or None when it cannot be read."""
    try:
        raw = json.loads((Path(data_dir) / SETTINGS).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    return type(raw) is dict and raw.get('enabled') is True


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp')
    try:
        tmp.write_text(json.dumps(data), encoding='utf-8')
        os.replace(tmp, path)
    finally:
        with suppress(OSError):
            tmp.unlink()


def set_enabled(data_dir, on):
    """Write the opt-in flag (and, when turning on, create the key). Takes effect at the next Hermes start."""
    _write_json(Path(data_dir) / SETTINGS, {'enabled': bool(on)})
    if on:
        load_key(data_dir)


def write_status(data_dir, registered, key=None, error=None, stopped=None):
    """Written by the plugin at load, and by a hook that stops (``stopped``: why), so `cachebust status` reports
    what the running hook actually did."""
    _write_json(Path(data_dir) / STATUS, {'hook_registered': bool(registered), 'key_id': key, 'error': error,
                                          'stopped': stopped, 'at': round(time.time(), 3)})


def clear_status(data_dir):
    with suppress(OSError):
        (Path(data_dir) / STATUS).unlink()


def status(data_dir):
    try:
        hook = json.loads((Path(data_dir) / STATUS).read_text(encoding='utf-8'))
        hook = hook if type(hook) is dict else None
    except (OSError, ValueError):
        hook = None
    key = load_key(data_dir, create=False)
    current = key_id(key) if key else None
    return {'enabled': enabled(data_dir), 'key_valid': key is not None, 'key_id': current, 'hook': hook,
            'hook_uses_current_key': None if not hook or not current
            else hook.get('hook_registered') is True and not hook.get('stopped') and hook.get('key_id') == current}


def delete_fingerprints(db_path, wait_s=2.0):
    """Delete every stored digest. Return (rows deleted, None), or (None, reason) when that was not possible now.

    Opens the ledger as the CLI's other writers do and waits up to ``wait_s`` for a busy one. No disk admission: a
    delete only frees pages, and a privacy request must not be refused because the ledger is full. The WAL is
    checkpointed straight after.
    """
    path = Path(db_path)
    if not path.is_file():
        return 0, None
    deadline = time.monotonic() + wait_s
    while True:
        try:
            with closing(connect_writer(path)) as db:
                with writer_transaction(db):
                    # The migration can be skipped (disk full): a ledger without the table has nothing to delete.
                    deleted = (db.execute('DELETE FROM cache_fingerprints').rowcount
                               if _has_table(db, 'cache_fingerprints') else 0)
                with suppress(sqlite3.Error):
                    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                return deleted, None
        except (OSError, sqlite3.Error) as error:
            busy = (getattr(error, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if not busy:
                if isinstance(error, LedgerTooNew):  # nothing prunes a too-new ledger: only upgrading tokenscope helps
                    return None, TOO_NEW
                return None, f'ledger unavailable ({type(error).__name__})'
            if time.monotonic() >= deadline:
                return None, 'ledger busy'
            time.sleep(0.1)


def forget(data_dir, db_path, wait_s=2.0):
    """`cachebust off`: delete the key (old digests can no longer confirm a guess) and the stored digests."""
    removed = False
    for name in (KEY_FILE, KEY_FILE + '.invalid'):
        with suppress(FileNotFoundError):
            (Path(data_dir) / name).unlink()
            removed = removed or name == KEY_FILE
    rows, reason = delete_fingerprints(db_path, wait_s)
    out = {'key_deleted': removed, 'fingerprint_rows_deleted': rows}
    if reason:
        out['fingerprint_rows_note'] = (
            f'{reason}: stored digests were not deleted; upgrade tokenscope, then run `cachebust off` again'
            if reason == TOO_NEW else f'{reason}: stored digests were not deleted now; they expire with retention')
    return out


# ---- hook side ----

def _names(tools):
    out = []
    for tool in tools:
        if type(tool) is dict:
            fn = tool.get('function')
            name = identifier(tool.get('name') or (fn.get('name') if type(fn) is dict else None))
            if name:
                out.append(name)
    return out


class _TooBig(Exception):
    pass


# Request-local cache decoration is removed only where Hermes puts it (agent/prompt_caching.py and the Anthropic
# adapter): the top level of each tool, each system block, each message, and each block of a message's content.
# A `cache_control` key anywhere else (a tool parameter, a tool_use input, a tool result) is user data and hashed.

def _marker_ttl(marker, ttls):
    ttl = marker.get('ttl') if type(marker) is dict else False
    seconds = MARKER_TTL_S.get(ttl) if ttl is None or type(ttl) is str else None
    if seconds:  # an unrecognised ttl is not guessed
        ttls.add(seconds)


def _unmark(value, ttls):
    """``value`` without its own top-level ``cache_control`` (recording the marker's TTL). Key order is kept."""
    if type(value) is not dict or 'cache_control' not in value:
        return value
    _marker_ttl(value['cache_control'], ttls)
    return {k: v for k, v in value.items() if k != 'cache_control'}


def _blocks(value, ttls):
    """A system or message-content block list, unmarked. Exactly one plain text part becomes that string: Hermes
    sends a marked string as ``[{'type': 'text', 'text': s, 'cache_control': m}]`` and the same string unmarked as
    ``s``. Multi-part content (a scaffold split) stays a list: it is different provider content."""
    if type(value) not in (list, tuple):
        return value
    items = [_unmark(v, ttls) for v in value]
    if len(items) == 1:
        part = items[0]
        if type(part) is dict and len(part) == 2 and part.get('type') == 'text' and type(part.get('text')) is str:
            return part['text']
    return items


def _message(value, ttls):
    value = _unmark(value, ttls)
    if type(value) is dict and type(value.get('content')) in (list, tuple):
        value = {**value, 'content': _blocks(value['content'], ttls)}  # 'content' keeps its place in key order
    return value


def _within(value, left):
    """Characters left after ``value``'s strings, raising ``_TooBig`` once below zero. Visits each node once and
    copies nothing, so an oversized message is abandoned before it is serialised."""
    stack = [value]
    while stack:
        v = stack.pop()
        t = type(v)
        if t is str:
            left -= len(v)
            if left < 0:
                raise _TooBig
        elif t is dict:
            stack.extend(v.values())
        elif t is list or t is tuple:
            stack.extend(v)
    return left


def _json(value):
    # Keys keep their insertion order: it is part of the rendered prompt, so a reordered schema can bust the cache
    # and must hash differently. No `default=`: an object that cannot be serialised must not hash to something
    # unstable.
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode('utf-8', 'surrogatepass')


# Stop reasons that prove this process's key is no longer the current one, so its rows may be purged.
CONFIRMED_STOPS = frozenset({'key_deleted', 'key_changed', 'disabled'})


def _signature(path):
    """(inode, mtime, size) of ``path``, or None when it does not exist. One os.stat, no read."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


class Fingerprinter:
    """Builds ``Fingerprint`` rows. State is per session, in memory, bounded; a restart loses only the diff.

    Delegated subagents run on other threads and share one instance: the session map is guarded by a lock, the
    hashing is not.

    With ``data_dir`` (the plugin passes it), ``active()`` re-checks the key and settings files at most every
    ``check_interval`` seconds of ``clock``: one ``os.stat`` each, and a read only when a file changed. If the key
    file is gone or now holds another key, or the settings no longer say enabled, the hook stops for the rest of the
    process and drops its session state. It never adopts a new key mid-run; the next Hermes start does.
    """

    def __init__(self, key, retention_seconds, max_sessions=64, max_history_bytes=MAX_HISTORY_BYTES, *,
                 data_dir=None, clock=time.monotonic, check_interval=CHECK_INTERVAL_S):
        if type(key) is not bytes or len(key) != KEY_BYTES:
            raise ValueError('cache-bust key must be 32 bytes')
        self._key = key
        self._retention = retention_seconds
        self.key_id = key_id(key)
        # session -> (last api_request_id, (id, state) before it, state after it); state = (tool names, history
        # hash, message count). A retry reuses its api_request_id, so it is compared with the state before that id.
        self._prev = OrderedDict()
        self._lock = threading.Lock()
        self._max = max_sessions
        self._max_history = max_history_bytes
        self.stopped = None  # why the hook stopped, once it has
        # True only when the stop is confirmed (key gone or replaced, or settings read and say off): then the rows
        # written under this key may be purged. A file that could not be read stops the hook but purges nothing,
        # because the key may still be current for another Hermes process.
        self.purge_stale = False
        self._dir = None if data_dir is None else Path(data_dir)
        self._clock, self._interval = clock, check_interval
        self._check_lock = threading.Lock()
        if self._dir is not None:
            # Signatures first, then the contents: a file replaced in between differs from its signature at the
            # first check, so it is read again then.
            self._key_sig, self._settings_sig = _signature(self._dir / KEY_FILE), _signature(self._dir / SETTINGS)
            self._next_check = clock() + check_interval
            reason = self._stale(_read(self._dir / KEY_FILE), _settings_state(self._dir))
            if reason:
                self._stop(reason)

    def _stale(self, key, on):
        if key is None:
            return 'key_deleted'
        if len(key) != KEY_BYTES or key_id(key) != self.key_id:
            return 'key_changed'
        if on is None:
            return 'settings_unreadable'
        return None if on else 'disabled'

    def active(self):
        """False once the hook has stopped. Cheap: a clock read, and every ``check_interval`` two ``os.stat``."""
        if self.stopped:
            return False
        if self._dir is None or self._clock() < self._next_check:
            return True
        if not self._check_lock.acquire(blocking=False):
            return True  # another thread is checking right now
        try:
            now = self._clock()
            if self.stopped or now < self._next_check:
                return not self.stopped
            self._next_check = now + self._interval
            reason = None
            try:
                key_sig, settings_sig = _signature(self._dir / KEY_FILE), _signature(self._dir / SETTINGS)
                if key_sig is None:
                    reason = 'key_deleted'
                elif key_sig != self._key_sig:
                    reason = self._stale(_read(self._dir / KEY_FILE), True)
                    self._key_sig = key_sig
                if reason is None and settings_sig != self._settings_sig:
                    reason = self._stale(self._key, _settings_state(self._dir))
                    self._settings_sig = settings_sig
            except OSError:
                reason = 'key_unreadable'  # cannot confirm the key is still current: fail closed
            if reason:
                self._stop(reason)
            return not self.stopped
        finally:
            self._check_lock.release()

    def _stop(self, reason):
        self.purge_stale = reason in CONFIRMED_STOPS
        self.stopped = reason
        with self._lock:
            self._prev.clear()
        try:  # report it, unless the status file now describes another process's key
            current = json.loads((self._dir / STATUS).read_text(encoding='utf-8'))
            if type(current) is dict and current.get('key_id') == self.key_id:
                write_status(self._dir, True, key=self.key_id, stopped=reason)
        except (OSError, ValueError):
            pass

    def _h(self, label, data):
        # The label separates segments, so equal bytes in two segments never give equal digests.
        return hmac.digest(self._key, label + b'\0' + data, 'sha256')[:16].hex()

    def _segment(self, label, value):
        try:
            return self._h(label, _json(value))
        except (TypeError, ValueError, RecursionError):
            return None

    def _history(self, messages, ttls):
        chars = left = self._max_history
        out = []
        try:
            for m in messages:
                chars = _within(m, chars)
                data = _json(_message(m, ttls))
                left -= len(data)
                if left < 0:
                    return None
                out.append(self._h(b'msg', data).encode())
        except (_TooBig, TypeError, ValueError, RecursionError):
            return None
        return out

    def row(self, payload):
        session, request = identifier(payload.get('session_id')), identifier(payload.get('api_request_id'))
        if session is None or request is None:
            return None
        ttls = set()
        system = payload.get('system_prompt')  # a str, or (native Anthropic) a list of text blocks
        system_hash = self._segment(b'system', _blocks(system, ttls)) if type(system) in (str, list) else None
        body = payload.get('request')
        body = body.get('body') if type(body) is dict else None
        tools = body.get('tools', []) if type(body) is dict else None
        tools_hash = (self._segment(b'tools', [_unmark(t, ttls) for t in tools]) if type(tools) is list
                      else None)
        names = _names(tools) if tools_hash else None
        messages = payload.get('request_messages')
        history = None
        if type(messages) is list:
            if messages and type(messages[0]) is dict and messages[0].get('role') == 'system':
                messages = messages[1:]  # chat-style routes carry the system prompt as message 0
            history = self._history(messages, ttls)
        full = None if history is None else self._h(b'history', b''.join(history))
        state = (names, full, None if history is None else len(history))
        with self._lock:
            last = self._prev.pop(session, None)
            if last is None:
                base_id, base = None, None
            elif last[0] == request:
                base_id, base = last[1]
            else:
                base_id, base = last[0], last[2]
            self._prev[session] = (request, (base_id, base), state)
            while len(self._prev) > self._max:
                self._prev.popitem(last=False)
        base_names, _, base_count = base if base else (None, None, None)
        diff = None
        if names is not None and base_names is not None:
            added, removed = sorted(set(names) - set(base_names)), sorted(set(base_names) - set(names))
            diff = {'added': added[:MAX_NAMES], 'removed': removed[:MAX_NAMES]}
            if len(added) > MAX_NAMES or len(removed) > MAX_NAMES:
                diff['truncated'] = True
            diff = json.dumps(diff, separators=(',', ':'))
        prefix = None
        if history is not None and base_count is not None:
            # Same label as the full history hash: it is compared with the previous request's full hash.
            prefix = self._h(b'history', b''.join(history[:base_count]))
        started = payload.get('started_at')
        started = float(started) if type(started) in (int, float) and 0 <= started < 10**11 else None
        return Fingerprint((session, request, started, self.key_id, system_hash, tools_hash, full, prefix,
                            state[2], base_count if prefix is not None else None,
                            len(tools) if tools_hash else None, diff, time.time() + self._retention,
                            base_id, max(ttls) if ttls else None, min(ttls) if ttls else None))


# ---- read side ----

def _gap(a, b):
    if a['ended_at'] is None or b['started_at'] is None:
        return None
    gap = b['started_at'] - a['ended_at']
    return gap if gap >= 0 else None


def _chained(a, b):
    """b's tool diff and history prefix were taken against a (not against a failed attempt or another call)."""
    return b['prev_api_request_id'] is not None and b['prev_api_request_id'] == a['request_id']


def _changed(a, b):
    """Segments whose hashes provably differ between consecutive calls a -> b, and those not comparable."""
    changed, unknown = [], []
    if a['key_id'] is None or b['key_id'] is None or a['key_id'] != b['key_id']:
        return changed, ['system_prompt', 'tool_set', 'history_rewrite']
    for cause, field in (('system_prompt', 'system_hash'), ('tool_set', 'tools_hash')):
        if a[field] is None or b[field] is None:
            unknown.append(cause)
        elif a[field] != b[field]:
            changed.append(cause)
    if (not _chained(a, b) or None in (a['history_hash'], b['history_prefix_hash'])
            or b['prev_message_count'] != a['message_count']):
        unknown.append('history_rewrite')
    elif a['history_hash'] != b['history_prefix_hash']:
        changed.append('history_rewrite')
    return changed, unknown


def cache_ttl(a, b, ttl=TTL_S):
    """Cache lifetime for the pair: the earlier call's markers (they set how long its entries live), else the later
    call's, else ``ttl``. Returns (shortest, longest, 'request' | 'default'). With mixed markers (say a 1h system
    prompt and a 5m message tail) the shortest is when part of the cached prefix starts to expire."""
    for row in (a, b):
        longest = row.get('cache_ttl_s')
        if longest:
            return row.get('cache_ttl_min_s') or longest, longest, 'request'
    return ttl, ttl, 'default'


def classify(a, b, ttl=TTL_S):
    """Return (cause, also_changed, gap_s) for call b following call a. Never names a cause without evidence."""
    gap = _gap(a, b)
    changed, _ = _changed(a, b)
    if gap is not None and gap > cache_ttl(a, b, ttl)[0]:
        return 'idle_ttl', changed, gap  # expiry alone explains a full rebuild; hashes are listed, not blamed
    if changed:
        return changed[0], changed[1:], gap
    return 'unknown', [], gap


FINGERPRINT_FIELDS = ('key_id', 'system_hash', 'tools_hash', 'history_hash', 'history_prefix_hash', 'message_count',
                      'prev_message_count', 'tool_count', 'tools_diff', 'prev_api_request_id', 'cache_ttl_s',
                      'cache_ttl_min_s')


def report(db_path, ttl=TTL_S, min_lost=MIN_LOST, limit=50):
    from .diagnose import _sid  # pseudonymous session label, as in `diagnose`

    with reader(db_path) as db:
        if db is None:
            return {'ledger': 'not_initialized'}
        columns = ({r[1] for r in db.execute('PRAGMA table_info(cache_fingerprints)')}
                   if _has_table(db, 'cache_fingerprints') else set())
        fp = ', '.join(f'f.{c}' if c in columns else f'NULL AS {c}' for c in FINGERPRINT_FIELDS)
        join = ('LEFT JOIN cache_fingerprints f ON f.session_id = r.session_id AND f.api_request_id = r.request_id'
                if columns else '')
        rows = [dict(r) for r in db.execute(
            f'''SELECT r.session_id, r.request_id, r.model, r.provider, r.started_at, r.ended_at,
                       r.cached_input_tokens, r.cache_write_tokens, {fp}
                FROM requests r {join}
                WHERE r.kind = 'main' AND r.outcome = 'success' AND r.session_id IS NOT NULL
                ORDER BY r.started_at, r.ended_at, r.event_id''')]
    sessions = {}
    for r in rows:
        sessions.setdefault(r['session_id'], []).append(r)
    by_cause = {c: {'calls': 0, 'write_tokens': 0} for c in CAUSES}
    skipped = {'no_previous_call': 0, 'no_cache_read_before': 0, 'cache_fields_missing': 0, 'below_threshold': 0}
    busts, pairs = [], 0
    for sid, calls in sessions.items():
        skipped['no_previous_call'] += 1
        for a, b in zip(calls, calls[1:]):
            pairs += 1
            if None in (a['cached_input_tokens'], a['cache_write_tokens'], b['cached_input_tokens'],
                        b['cache_write_tokens']):
                skipped['cache_fields_missing'] += 1
                continue
            if a['cached_input_tokens'] <= 0:
                skipped['no_cache_read_before'] += 1
                continue
            lost = a['cached_input_tokens'] + a['cache_write_tokens'] - b['cached_input_tokens']
            if b['cache_write_tokens'] <= 0 or lost < min_lost:
                skipped['below_threshold'] += 1
                continue
            cause, also, gap = classify(a, b, ttl)
            used_ttl, longest_ttl, ttl_source = cache_ttl(a, b, ttl)
            by_cause[cause]['calls'] += 1
            by_cause[cause]['write_tokens'] += b['cache_write_tokens']
            diff = None
            if b['tools_diff'] and _chained(a, b):  # a diff taken against another call would mislead
                with suppress(ValueError):
                    diff = json.loads(b['tools_diff'])
            note = None
            if cause == 'idle_ttl' and gap <= longest_ttl:
                note = (f'past the {used_ttl}s markers but within the {longest_ttl}s ones: segments marked '
                        f'{longest_ttl}s may still have been read from cache')
            busts.append({'session': _sid(sid), 'request_id': b['request_id'], 'started_at': b['started_at'],
                          'model': b['model'], 'cause': cause, 'also_changed': also,
                          'gap_s': None if gap is None else round(gap, 1), 'ttl_s': used_ttl,
                          'ttl_max_s': longest_ttl, 'ttl_source': ttl_source, 'ttl_note': note,
                          'lost_read_tokens': lost,
                          'cache_write_tokens': b['cache_write_tokens'], 'tool_diff': diff})
    busts.sort(key=lambda x: -x['cache_write_tokens'])
    return {'label': 'diagnosis from keyed hashes; a cause is named only with evidence',
            'ttl_s': ttl, 'min_lost_tokens': min_lost, 'sessions': len(sessions),
            'fingerprint_rows': sum(r['key_id'] is not None for r in rows), 'main_calls': len(rows),
            'consecutive_pairs': pairs, 'busts': sum(c['calls'] for c in by_cause.values()),
            'by_cause': by_cause, 'not_a_bust': skipped, 'top': busts[:limit]}


def render(data):
    if data.get('ledger') == 'not_initialized':
        return 'cachebust: ledger not initialized'
    lines = [f"cache busts: {data['busts']} in {data['consecutive_pairs']} call pairs "
             f"({data['fingerprint_rows']}/{data['main_calls']} calls fingerprinted; default ttl {data['ttl_s']}s)"]
    lines += [f"  {c:<16} calls {v['calls']:>4}  write {v['write_tokens']:>10,}" for c, v in data['by_cause'].items()]
    lines += [f"  {b['session']} {b['cause']:<15} lost~{b['lost_read_tokens']:,} write {b['cache_write_tokens']:,}"
              f"{' also ' + ','.join(b['also_changed']) if b['also_changed'] else ''}" for b in data['top'][:10]]
    if not data['fingerprint_rows']:
        lines.append('  no fingerprints: run `tokenscope cachebust on`, restart Hermes; only idle_ttl can be named from timing.')
    return '\n'.join(lines)
