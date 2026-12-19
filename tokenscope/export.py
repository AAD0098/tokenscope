"""Offline export of ledger rows as CSV, JSONL or OTLP/JSON spans (OpenTelemetry GenAI conventions). No network.

Only ledger metadata is exported (no prompt text exists there). Ids are short hashes unless asked otherwise.
"""

import csv
import datetime
import hashlib
import io
import json
import os
import sqlite3
import tempfile

from . import sources
from .core import SPLIT_COLUMNS, reader
from .diagnose import DEFAULT_WEIGHTS, usage_known, weighted

# GenAI conventions moved out of semantic-conventions into their own repo; attribute names below follow this release.
SEMCONV = 'open-telemetry/semantic-conventions-genai v0.1.0 (depends on semantic-conventions v1.45.0)'
SEMCONV_STATUS = 'Development'  # attribute names may still change; pinned here and in docs/export.md
FORMATS = ('csv', 'jsonl', 'otlp-json')
COLUMNS = ('profile', 'event_id', 'session_id', 'turn_id', 'kind', 'outcome', 'provider', 'model', 'api_mode', 'aux_task',
           'started_at', 'started_at_epoch', 'ended_at', 'ended_at_epoch', 'duration_ms', 'retry_count', 'error_type',
           'status_code', 'input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_tokens',
           'reasoning_tokens', 'weighted', 'cache_write_5m_tokens', 'cache_write_1h_tokens')
TOKENS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_tokens')


def load_rows(home, only=None, since=None, all_outcomes=False):
    """Ledger rows tagged with 'profile', oldest first. Default: successful calls (sources.load_requests)."""
    if not all_outcomes:
        return sources.load_requests(home, only, since)
    rows = []
    for name, d in sources.profile_dirs(home, only):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                q = 'SELECT * FROM requests WHERE started_at IS NOT NULL' + (' AND started_at >= ?' if since is not None else '')
                rows += [dict(r, profile=name) for r in db.execute(q, (since,) if since is not None else ())]
        except (OSError, sqlite3.Error):
            continue
    return sorted(rows, key=lambda r: r['started_at'])


def _iso(t):
    return None if t is None else datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat(
        timespec='milliseconds').replace('+00:00', 'Z')


def _short(value, raw):
    return None if value is None else value if raw else sources.sid8(value)


def record(row, include_ids=False):
    """One flat export record. NULL stays None; weighted is None unless input and output tokens are known."""
    s, e = row['started_at'], row['ended_at']
    return {'profile': row['profile'], 'event_id': _short(row['event_id'], include_ids),
            'session_id': _short(row['session_id'], include_ids), 'turn_id': _short(row['turn_id'], include_ids),
            **{k: row[k] for k in ('kind', 'outcome', 'provider', 'model', 'api_mode', 'aux_task')},
            'started_at': _iso(s), 'started_at_epoch': s, 'ended_at': _iso(e), 'ended_at_epoch': e,
            'duration_ms': None if s is None or e is None else round((e - s) * 1000),
            **{k: row[k] for k in ('retry_count', 'error_type', 'status_code', *TOKENS, 'reasoning_tokens')},
            'weighted': round(sum(weighted(row, DEFAULT_WEIGHTS).values()), 3) if usage_known(row) else None,
            # NULL = the cache-write TTL split is unknown (a ledger from before schema 4 has no such columns)
            **{k: row.get(k) for k in SPLIT_COLUMNS}}


def _hex(row, salt, n):
    return hashlib.sha256(f"{salt}\0{row['profile']}\0{row['event_id']}".encode()).hexdigest()[:n]


def _nanos(t):
    return str(round(t * 1_000_000) * 1000)  # microsecond precision, as a decimal string (OTLP/JSON int64)


def _attr(key, value):
    if isinstance(value, bool):
        v = {'boolValue': value}
    elif isinstance(value, int):
        v = {'intValue': str(value)}
    elif isinstance(value, float):
        v = {'doubleValue': value}
    else:
        v = {'stringValue': str(value)}
    return {'key': key, 'value': v}


def span(row, include_ids=False):
    rec = record(row, include_ids)
    ok = row['outcome'] == 'success'
    pairs = [('gen_ai.operation.name', 'chat'), ('gen_ai.provider.name', row['provider']),
             ('gen_ai.request.model', row['model']), ('gen_ai.conversation.id', rec['session_id']),
             ('gen_ai.usage.input_tokens', row['input_tokens']), ('gen_ai.usage.output_tokens', row['output_tokens']),
             ('gen_ai.usage.cache_read.input_tokens', row['cached_input_tokens']),
             ('gen_ai.usage.cache_write.input_tokens', row['cache_write_tokens']),
             ('error.type', None if ok else row['error_type'] or '_OTHER'),
             ('http.response.status_code', row['status_code']), ('tokenscope.profile', row['profile']),
             ('tokenscope.kind', row['kind']), ('tokenscope.outcome', row['outcome']),
             ('tokenscope.api_mode', row['api_mode']), ('tokenscope.aux_task', row['aux_task']),
             ('tokenscope.retry_count', row['retry_count']), ('tokenscope.reasoning_tokens', row['reasoning_tokens']),
             ('tokenscope.weighted_units', rec['weighted']),
             ('tokenscope.cache_write_5m_tokens', rec['cache_write_5m_tokens']),
             ('tokenscope.cache_write_1h_tokens', rec['cache_write_1h_tokens'])]
    s = row['started_at']
    return {'traceId': _hex(row, 'trace', 32), 'spanId': _hex(row, 'span', 16),
            'name': f"chat {row['model']}" if row['model'] else 'chat', 'kind': 3,  # SPAN_KIND_CLIENT
            'startTimeUnixNano': _nanos(s), 'endTimeUnixNano': _nanos(row['ended_at'] if row['ended_at'] is not None else s),
            'attributes': [_attr(k, v) for k, v in pairs if v is not None],
            'status': {'code': 1} if ok else {'code': 2}}


def _version():
    from .cli import installed_version  # the distribution that owns this package, never an unrelated `tokenscope`

    return installed_version()


def otlp(rows, include_ids=False):
    """OTLP/JSON ExportTraceServiceRequest: resourceSpans -> scopeSpans -> spans (one span per call)."""
    res = [('service.name', 'hermes-agent'), ('tokenscope.version', _version())]
    return {'resourceSpans': [{'resource': {'attributes': [_attr(k, v) for k, v in res if v]},
                               'scopeSpans': [{'scope': {'name': 'tokenscope.export', 'attributes': [
                                   _attr('tokenscope.semconv', SEMCONV), _attr('tokenscope.semconv.status', SEMCONV_STATUS)]},
                                   'spans': [span(r, include_ids) for r in rows]}]}]}


def _cell(v):
    """CSV only: a string a spreadsheet would run as a formula gets a leading apostrophe."""
    return "'" + v if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r') else v


def render(rows, fmt, include_ids=False):
    if fmt == 'otlp-json':
        return json.dumps(otlp(rows, include_ids), indent=2) + '\n'
    recs = [record(r, include_ids) for r in rows]
    if fmt == 'jsonl':
        return ''.join(json.dumps(r) + '\n' for r in recs)
    buf = io.StringIO()
    w = csv.DictWriter(buf, COLUMNS, lineterminator='\n')
    w.writeheader()
    w.writerows({k: '' if v is None else _cell(v) for k, v in r.items()} for r in recs)
    return buf.getvalue()


def write_atomic(path, text, force=False):
    """Write via a private temp file in the target directory. Without `force` the final name is created exclusively
    (FileExistsError if present), so there is no exists()/replace race and no pre-planted temp name to follow."""
    path = os.fspath(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix='.export-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        if force:
            os.replace(tmp, path)
            return
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise
        except OSError:  # no hard links on this filesystem: claim the name exclusively, then replace it whole
            open(path, 'x').close()
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
