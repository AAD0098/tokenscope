"""Provider-independent usage recording: ``tokenscope.usage.v1`` events into per-agent ledgers (docs/sdk.md).

Invariants: an event is validated with core's own validators, so the bounds match the Hermes observer; a missing
field is NULL, never 0; free text is never stored (identifiers only, unknown keys rejected, messages never echo a
value); rows go through core's writer and ``insert`` into the unchanged ``requests`` table, and ``event_id`` is the
key, so recording an event twice counts it once. ``input_tokens`` is the TOTAL prompt, cache reads and writes included.
"""

import logging
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, suppress

from . import sources
from .core import (HEALTH_RESERVE, SPLIT_COLUMNS, TOKEN_FIELDS, LedgerTooNew, Request, _integer, _timestamp, admit, connect_writer,
                   identifier, insert, maintain, max_ledger_bytes, retention_window, writer_transaction)

SCHEMA = 'tokenscope.usage.v1'
IDENTIFIERS = ('event_id', 'request_id', 'provider', 'model', 'api_mode', 'session_id', 'turn_id', 'error_type',
               'finish_reason')
FIELDS = frozenset({'schema', 'agent', 'outcome', 'kind', 'started_at', 'ended_at', 'first_chunk_at', 'retry_count',
                    'status_code', *IDENTIFIERS, *TOKEN_FIELDS, *SPLIT_COLUMNS})
REQUIRED = ('agent', 'event_id', 'outcome', 'started_at')
LEDGER_OUTCOME = {'success': 'success', 'failure': 'failed'}


def _get(event, name, check, what):
    """The checked value of an optional field: None when absent or null, ValueError when present but invalid."""
    value = event.get(name)
    if value is None:
        return None
    checked = check(value)
    if checked is None:
        raise ValueError(f'{name} must be {what}')
    return checked


def _unknown(keys):
    names = sorted(k[:40] if type(k) is str and identifier(k) else '<invalid>' for k in keys)
    return f'unknown field(s) not allowed: {", ".join(names)}'


def validate(event):
    """Return the normalised event (every field present, missing = None) or raise ValueError. Never echoes values."""
    if type(event) is not dict:
        raise ValueError('event must be a JSON object')
    if unknown := [k for k in event if k not in FIELDS]:
        raise ValueError(_unknown(unknown))
    if event.get('schema', SCHEMA) != SCHEMA:
        raise ValueError(f'schema must be {SCHEMA}')
    for name in REQUIRED:
        if event.get(name) is None:
            raise ValueError(f'missing required field: {name}')
    agent = event['agent']
    if not sources.valid_agent(agent):
        raise ValueError('agent must match [a-z0-9][a-z0-9_-]{0,63} and not be a reserved device name')
    if type(event['outcome']) is not str or event['outcome'] not in LEDGER_OUTCOME:
        raise ValueError('outcome must be success or failure')
    kind = 'main' if event.get('kind') is None else event['kind']  # null = absent = the default
    if type(kind) is not str or kind not in ('main', 'auxiliary'):
        raise ValueError('kind must be main or auxiliary')
    out = {'schema': SCHEMA, 'agent': agent, 'outcome': event['outcome'], 'kind': kind}
    for name in IDENTIFIERS:
        out[name] = _get(event, name, identifier, 'an identifier (letters, digits, _.:/@+-, max 256, no spaces)')
    for name in ('started_at', 'ended_at', 'first_chunk_at'):
        out[name] = _get(event, name, _timestamp, 'epoch seconds')
    for name in ('retry_count', 'status_code', *TOKEN_FIELDS, *SPLIT_COLUMNS):
        out[name] = _get(event, name, _integer, 'an integer between 0 and 2147483647')
    out['request_id'] = out['request_id'] or out['event_id']
    _check_consistent(out)
    return out


def _check_consistent(e):
    started, ended, first = e['started_at'], e['ended_at'], e['first_chunk_at']
    if ended is not None and ended < started:
        raise ValueError('ended_at must not be before started_at')
    if first is not None and (first < started or (ended is not None and first > ended)):
        raise ValueError('first_chunk_at must lie between started_at and ended_at')
    if e['kind'] == 'auxiliary' and (first is not None or e['finish_reason'] is not None):
        raise ValueError('first_chunk_at and finish_reason apply to kind main only')
    if e['outcome'] == 'success' and (e['error_type'] is not None or e['status_code'] is not None):
        raise ValueError('error_type and status_code apply to outcome failure only')
    if e['status_code'] is not None and not 100 <= e['status_code'] <= 599:
        raise ValueError('status_code must be an HTTP status between 100 and 599')
    total, out, cached, wrote, reasoning = (e[k] for k in TOKEN_FIELDS)
    if total is not None and any(v is not None and v > total for v in (cached, wrote)):
        raise ValueError('cached_input_tokens and cache_write_tokens must not exceed input_tokens')
    if total is not None and cached is not None and wrote is not None and cached + wrote > total:
        raise ValueError('cached_input_tokens + cache_write_tokens must not exceed input_tokens')
    five, hour = (e[k] for k in SPLIT_COLUMNS)
    if (five is None) != (hour is None):
        raise ValueError('cache_write_5m_tokens and cache_write_1h_tokens must be given together or not at all')
    if five is not None and (wrote is None or five + hour != wrote):
        raise ValueError('cache_write_5m_tokens + cache_write_1h_tokens must equal cache_write_tokens')
    if out is not None and reasoning is not None and reasoning > out:
        raise ValueError('reasoning_tokens must not exceed output_tokens')


def _row(e):
    """The ``requests`` row for a normalised event, in core's column order (core.project builds the same tuple)."""
    row = Request((e['event_id'], e['request_id'], e['kind'], LEDGER_OUTCOME[e['outcome']], e['session_id'],
                   e['turn_id'], None, e['provider'], e['model'], e['api_mode'], None, e['started_at'], e['ended_at'],
                   e['retry_count'], e['error_type'], e['status_code'], *(e[k] for k in TOKEN_FIELDS)))
    if any(e[k] is not None for k in SPLIT_COLUMNS):
        row.split = tuple(e[k] for k in SPLIT_COLUMNS)
    if e['kind'] == 'main' and (e['first_chunk_at'] is not None or e['finish_reason'] is not None):
        row.timing = (e['first_chunk_at'], e['finish_reason'])
    return row


def ledger_path(home, agent):
    return sources.agent_dir(home, agent) / 'tokenscope' / 'ledger.sqlite3'


def record_many(events, home=None):
    """Write events; return ``(written, rejected)``. ``rejected`` is ``[(index into events, reason)]``; ``written``
    counts new rows only (a repeated event_id is a no-op). One connection and transaction per agent, committed agent
    by agent: if a later agent's write fails, earlier agents keep their rows (a rerun is idempotent). After each write
    one bounded batch of expired rows is pruned (core.maintain), so agent ledgers honour the retention window too."""
    home, rejected, by_agent = sources.hermes_home(home), [], {}
    for i, event in enumerate(events):
        try:
            e = validate(event)
        except ValueError as error:
            rejected.append((i, str(error)))
        else:
            by_agent.setdefault(e['agent'], []).append(_row(e))
    written, retention, max_bytes = 0, retention_window(), max_ledger_bytes()
    for agent, rows in by_agent.items():
        path = ledger_path(home, agent)
        with closing(connect_writer(path, max_bytes=max_bytes, retention_seconds=retention)) as db:
            with writer_transaction(db):
                saved = sum(insert(db, row, retention) for row in rows)
                if saved:
                    admit(db, path.resolve(), max_bytes, reserve=HEALTH_RESERVE)
            written += saved
            with suppress(OSError, sqlite3.Error):  # housekeeping only: never fails a write that committed
                maintain(db, path.resolve(), max_bytes)
    return written, rejected


def record(event, home=None):
    """Write one event; True when new, False when its event_id was already recorded. Raises ValueError if invalid."""
    written, rejected = record_many([event], home)
    if rejected:
        raise ValueError(rejected[0][1])
    return bool(written)


@contextmanager
def track(agent, *, home=None, **fields):
    """Time a call and record it. Yields a dict: the caller sets ``input_tokens`` etc. on it. An exception becomes
    outcome failure (type name only) and is re-raised. Recording problems are logged, never raised: telemetry must
    not break the call it measures."""
    began, own_start = time.monotonic(), 'started_at' not in fields
    event = {'agent': agent, 'event_id': uuid.uuid4().hex, 'started_at': time.time(), **fields}
    try:
        yield event
    except BaseException as error:
        status = getattr(error, 'status_code', None)
        event.update(outcome='failure', error_type=type(error).__name__,
                     status_code=status if type(status) is int and 100 <= status <= 599 else None)
        raise
    else:
        event['outcome'] = 'success'
    finally:
        # Timing our own start: ended_at = started_at + monotonic elapsed, so a wall-clock step cannot invert it.
        event['ended_at'] = (event['started_at'] + (time.monotonic() - began)
                             if own_start and type(event['started_at']) is float else time.time())
        try:
            record(event, home)
        except LedgerTooNew:
            pass  # connect_writer already warned once for the process; a warning per call would flood the log
        except Exception as error:  # noqa: BLE001 - never mask the caller's exception or break its call
            logging.getLogger('tokenscope').warning('usage not recorded: %s', type(error).__name__)
