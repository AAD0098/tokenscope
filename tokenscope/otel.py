"""Ingest OTLP/JSON traces (GenAI spans) and logs (Claude Code events) into per-agent ledgers (docs/otel.md).

Invariants: every write goes through ``sdk.validate`` / ``sdk.record_many``. Each mapping reads a strict ALLOWLIST of
attributes (``SPAN_KEYS``, ``LOG_KEYS``); every other attribute, the log body, and money fields are never looked at,
stored or logged. Unknown is NULL, never 0. ``event_id`` is a hash of stable source identifiers, so re-ingesting the
same input writes nothing. Protobuf is not supported (stdlib only). The receiver is loopback-only, POST-only, JSON-only.
"""

import datetime
import hashlib
import http.server
import json
import math
import re
import socket
import sqlite3
import sys
import threading
import time
from collections import Counter

from . import sdk, sources

NO_PROTOBUF = ('protobuf OTLP is not supported: use JSON (OTEL_EXPORTER_OTLP_PROTOCOL=http/json, or the '
               'OpenTelemetry Collector file exporter with JSON encoding)')
LOOPBACK = ('127.0.0.1', '::1', 'localhost')
CLAUDE_AGENT = 'claude-code'
OPERATIONS = ('chat', 'text_completion', 'generate_content')
BENIGN = ('unsupported event name', 'unsupported span', 'unsupported signal')  # not errors: other events are normal
# Attribute names: GenAI ones as tokenscope/export.py emits them; Claude Code ones from its monitoring docs.
SPAN_TOKENS = {'gen_ai.usage.input_tokens': 'input_tokens', 'gen_ai.usage.output_tokens': 'output_tokens',
               'gen_ai.usage.cache_read.input_tokens': 'cached_input_tokens',
               'gen_ai.usage.cache_write.input_tokens': 'cache_write_tokens',
               'tokenscope.reasoning_tokens': 'reasoning_tokens',
               'tokenscope.cache_write_5m_tokens': 'cache_write_5m_tokens',
               'tokenscope.cache_write_1h_tokens': 'cache_write_1h_tokens'}
SPAN_KEYS = frozenset({'gen_ai.operation.name', 'gen_ai.provider.name', 'gen_ai.request.model',
                       'gen_ai.conversation.id', 'error.type', 'http.response.status_code', 'tokenscope.kind',
                       'tokenscope.api_mode', 'tokenscope.retry_count', *SPAN_TOKENS})
LOG_KEYS = frozenset({'event.name', 'event.timestamp', 'event.sequence', 'session.id', 'prompt.id', 'model',
                      'duration_ms', 'ttft_ms', 'input_tokens', 'output_tokens', 'cache_read_tokens',
                      'cache_creation_tokens', 'request_id', 'status_code'})


class InputError(ValueError):
    """The input is not usable OTLP/JSON at all (CLI exit 3, HTTP 400)."""


# --- decoding -------------------------------------------------------------------------------------------------

def _value(v):
    """An OTLP/JSON AnyValue scalar (intValue may be a string); None for anything else, including lists/maps."""
    if type(v) is not dict:
        return None
    if type(v.get('stringValue')) is str:
        return v['stringValue']
    if type(v.get('boolValue')) is bool:
        return v['boolValue']
    d = v.get('doubleValue')
    if type(d) is float or (type(d) is int and abs(d) < 2**53):  # a huge JSON int would overflow float maths
        return d
    n = v.get('intValue')
    if (type(n) is int and abs(n) < 2**63) or (type(n) is str and re.fullmatch(r'-?\d{1,19}', n)):
        return int(n)
    return None


def _attrs(items, allowed):
    """{key: scalar} for allowlisted keys only; nothing else is read."""
    return {kv['key']: _value(kv.get('value')) for kv in _dicts(items)
            if type(kv.get('key')) is str and kv['key'] in allowed}


def _dicts(x):
    return [i for i in x if type(i) is dict] if type(x) is list else []


def _nanos(v):
    """Unix nanoseconds (string or int) -> epoch seconds; None when absent, zero or malformed."""
    if type(v) not in (int, str) or (type(v) is str and len(v) > 19):
        return None
    try:
        n = int(v)
    except ValueError:
        return None
    return n / 10**9 if 0 < n < 2**63 else None  # int / int is correctly rounded; n / 1e9 is not (n exceeds 2**53)


def _iso(v):
    try:
        d = datetime.datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).timestamp()


def _count(v):
    """A token count: a non-negative integer (a whole double is fine), else None = unknown."""
    if type(v) is float and v.is_integer():
        v = int(v)
    return v if type(v) is int and 0 <= v <= 2**31 - 1 else None


def _millis(v):
    """Milliseconds -> seconds; None when absent, negative or not finite."""
    ok = type(v) is float or (type(v) is int and abs(v) < 2**53)
    return v / 1000 if ok and math.isfinite(v) and v >= 0 else None


def _event_id(agent, *parts):
    return 'otlp-' + hashlib.sha256('\0'.join((agent, *map(str, parts))).encode()).hexdigest()[:32]


# --- mappings -------------------------------------------------------------------------------------------------

def map_span(span, service):
    """(event, None) or (None, reason) for a GenAI span as tokenscope/export.py writes it."""
    a = _attrs(span.get('attributes'), SPAN_KEYS)
    if a.get('gen_ai.operation.name') not in OPERATIONS:
        return None, 'unsupported span'
    started, ended = _nanos(span.get('startTimeUnixNano')), _nanos(span.get('endTimeUnixNano'))
    trace, sid = span.get('traceId'), span.get('spanId')
    if not (started and type(trace) is str and type(sid) is str):
        return None, 'missing required field'
    if not sources.valid_agent(service):
        return None, 'missing required field'
    status = span.get('status')
    failed = type(status) is dict and status.get('code') in (2, 'STATUS_CODE_ERROR')
    error_type = None if a.get('error.type') == '_OTHER' else a.get('error.type')  # export's stand-in for unknown
    return {'agent': service, 'event_id': _event_id(service, 'span', trace, sid), 'started_at': started,
            'ended_at': ended, 'outcome': 'failure' if failed else 'success', 'kind': a.get('tokenscope.kind'),
            'provider': a.get('gen_ai.provider.name'), 'model': a.get('gen_ai.request.model'),
            'api_mode': a.get('tokenscope.api_mode'), 'session_id': a.get('gen_ai.conversation.id'),
            'retry_count': _count(a.get('tokenscope.retry_count')),
            'error_type': error_type if failed else None,
            'status_code': _count(a.get('http.response.status_code')) if failed else None,
            **{field: _count(a.get(key)) for key, field in SPAN_TOKENS.items()}}, None


def _input_total(a):
    """Claude Code's ``input_tokens`` excludes cache reads and writes; TokenScope's is the TOTAL prompt. Unknown if
    any of the three parts is missing: a missing cache count is not 0."""
    parts = [_count(a.get(k)) for k in ('input_tokens', 'cache_read_tokens', 'cache_creation_tokens')]
    return None if None in parts else sum(parts)


def map_log(rec, agent):
    """(event, None) or (None, reason) for ``claude_code.api_request`` / ``claude_code.api_error`` log records.

    The event time (``timeUnixNano``, else ``event.timestamp``) is taken as when the request ENDED: Claude Code logs
    the event once the response (with its token counts) is known. ``started_at`` = that time - ``duration_ms``; with
    no duration, ``started_at`` is the event time and ``ended_at`` stays NULL. ``first_chunk_at`` = ``started_at`` +
    ``ttft_ms`` only when that lies within the duration."""
    a = _attrs(rec.get('attributes'), LOG_KEYS)
    name = a.get('event.name')
    name = name.removeprefix('claude_code.') if type(name) is str else None
    if name not in ('api_request', 'api_error'):
        return None, 'unsupported event name'
    when = _nanos(rec.get('timeUnixNano')) or _iso(a.get('event.timestamp')) or _nanos(rec.get('observedTimeUnixNano'))
    if when is None:
        return None, 'missing required field'
    agent = agent or CLAUDE_AGENT
    duration, ttft = _millis(a.get('duration_ms')), _millis(a.get('ttft_ms'))
    started, ended = (when - duration, when) if duration is not None else (when, None)
    first = min(started + ttft, ended) if ttft is not None and duration is not None and ttft <= duration else None
    request_id = a.get('request_id')
    key = ('log', name, request_id) if request_id else ('log', name, f'{when:.6f}', a.get('session.id'),
                                                        a.get('event.sequence'))
    ok = name == 'api_request'
    return {'agent': agent, 'event_id': _event_id(agent, *key), 'started_at': started, 'ended_at': ended,
            'first_chunk_at': first, 'outcome': 'success' if ok else 'failure', 'provider': 'anthropic',
            'model': a.get('model'), 'request_id': request_id, 'session_id': a.get('session.id'),
            'turn_id': a.get('prompt.id'), 'status_code': None if ok else _count(a.get('status_code')),
            'input_tokens': _input_total(a) if ok else None,
            'output_tokens': _count(a.get('output_tokens')) if ok else None,
            'cached_input_tokens': _count(a.get('cache_read_tokens')) if ok else None,
            'cache_write_tokens': _count(a.get('cache_creation_tokens')) if ok else None}, None


# --- documents ------------------------------------------------------------------------------------------------

def parse_documents(text):
    """One JSON document or NDJSON (one per line, the Collector file exporter format) -> [dict]. InputError otherwise."""
    text = text.removeprefix('\ufeff')  # a BOM (common from Windows tools) is not part of line 1
    try:
        whole = json.loads(text)
    except (ValueError, RecursionError):
        whole = None
    if type(whole) is dict:
        return [whole]
    docs = []
    for n, line in enumerate(text.split('\n'), 1):  # not splitlines(): U+2028 etc. may sit raw inside strings
        line = line.removesuffix('\r')
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except (ValueError, RecursionError):
            raise InputError(f'line {n} is not valid JSON. {NO_PROTOBUF}') from None
        if type(doc) is not dict:
            raise InputError(f'line {n} is not a JSON object')
        docs.append(doc)
    if not docs:
        raise InputError('no OTLP/JSON document in input')
    return docs


SIGNALS = {'traces': ('resourceSpans', 'scopeSpans', 'spans'), 'logs': ('resourceLogs', 'scopeLogs', 'logRecords')}


def _records(doc, signal):
    """[(record, resource service.name)] for one signal of an ExportXServiceRequest document."""
    top, mid, leaf = SIGNALS[signal]
    out = []
    for resource in _dicts(doc.get(top)):
        res = resource.get('resource') if type(resource.get('resource')) is dict else {}
        service = _attrs(res.get('attributes'), {'service.name'}).get('service.name')
        out += [(rec, service) for scope in _dicts(resource.get(mid)) for rec in _dicts(scope.get(leaf))]
    return out


def ingest(docs, agent=None, home=None, dry_run=False, signal=None):
    """Map, validate and record OTLP/JSON documents; return the counts (never any content).

    ``signal`` limits the work to 'traces' or 'logs' (the receiver's path); None reads both and needs each document to
    be an OTLP export request. ``skipped`` holds benign skips (other event names) and the two reasons that count as
    ``rejected``: 'missing required field' and 'rejected by validate'."""
    events, seen, skipped = [], 0, Counter()
    for doc in docs:
        if signal is None and not any(k in doc for k in ('resourceSpans', 'resourceLogs', 'resourceMetrics')):
            raise InputError('not an OTLP/JSON export request (no resourceSpans or resourceLogs)')
        skipped['unsupported signal'] += 'resourceMetrics' in doc and signal is None
        for sig in (signal,) if signal else SIGNALS:
            for rec, service in _records(doc, sig):
                seen += 1
                event, reason = (map_span(rec, agent or service) if sig == 'traces' else map_log(rec, agent))
                if event:
                    events.append(event)
                else:
                    skipped[reason] += 1
    if dry_run:
        written, bad = 0, []
        for i, event in enumerate(events):
            try:
                sdk.validate(event)
            except ValueError as exc:
                bad.append((i, str(exc)))
    else:
        written, bad = sdk.record_many(events, home)
    skipped['rejected by validate'] += len(bad)
    return {'documents': len(docs), 'records': seen, 'mapped': len(events), 'valid': len(events) - len(bad),
            'written': written, 'duplicates': 0 if dry_run else len(events) - len(bad) - written,
            'rejected': skipped['missing required field'] + len(bad),
            'skipped': {k: v for k, v in skipped.items() if v}, 'details': [r for _, r in bad[:5]],
            'dry_run': dry_run}


def render(r):
    skipped = ', '.join(f'{k} {v}' for k, v in r['skipped'].items()) or 'none'
    first = f"valid {r['valid']}" if r['dry_run'] else f"written {r['written']}"
    lines = [f"documents {r['documents']}, records {r['records']}, mapped {r['mapped']}, {first}, "
             f"duplicates {r['duplicates']}, rejected {r['rejected']}, skipped: {skipped}"]
    return '\n'.join(lines + [f'  {d}' for d in r['details']])


def run_ingest(args):
    """``tokenscope ingest otlp``. Exit 0 ok, 1 some rejected, 2 ledger not writable, 3 unreadable or invalid input."""
    if args.agent is not None and not sources.valid_agent(args.agent):
        print('tokenscope ingest: --agent must match [a-z0-9][a-z0-9_-]{0,63} and not be a reserved device name',
              file=sys.stderr)
        return 3
    if args.file in (None, '-') and (sys.stdin is None or sys.stdin.isatty()):
        print('tokenscope ingest: give a file, or pipe OTLP/JSON on stdin', file=sys.stderr)
        return 3
    try:
        if args.file in (None, '-'):
            text = sys.stdin.buffer.read().decode('utf-8')
        else:
            with open(args.file, encoding='utf-8') as f:
                text = f.read()
        docs = parse_documents(text)
    except UnicodeDecodeError:
        print(f'tokenscope ingest: input is not UTF-8 JSON. {NO_PROTOBUF}', file=sys.stderr)
        return 3
    except OSError as exc:
        print(f'tokenscope ingest: cannot read input: {type(exc).__name__}', file=sys.stderr)
        return 3
    except InputError as exc:
        print(f'tokenscope ingest: {exc}', file=sys.stderr)
        return 3
    try:
        result = ingest(docs, args.agent, args.home, args.dry_run)
    except (OSError, sqlite3.Error) as exc:
        print(f'tokenscope ingest: could not write ledger: {type(exc).__name__}', file=sys.stderr)
        return 2
    except ValueError as exc:  # InputError, or an invalid TOKENSCOPE_MAX_BYTES / TOKENSCOPE_RETENTION_SECONDS setting
        print(f'tokenscope ingest: {exc}', file=sys.stderr)
        return 3
    except Exception as exc:  # never a traceback, never input content
        print(f'tokenscope ingest: internal error ({type(exc).__name__}); input not ingested', file=sys.stderr)
        return 3
    print(json.dumps(result, indent=2) if args.json else render(result))
    return int(bool(result['rejected']))


# --- receiver -------------------------------------------------------------------------------------------------

PATHS = {'/v1/traces': 'traces', '/v1/logs': 'logs'}
REJECTED = {'traces': 'rejectedSpans', 'logs': 'rejectedLogRecords'}
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
READ_DEADLINE = 30.0  # seconds for the whole request body
MAX_HANDLERS = 8
ERRORS = {400: 'bad request', 404: 'not found', 405: 'method not allowed', 408: 'request timeout'}


def _host_name(header):
    if header.startswith('['):  # [::1]:4318
        return header[1:].partition(']')[0].lower()
    return (header.rpartition(':')[0] if ':' in header else header).lower()


class _Handler(http.server.BaseHTTPRequestHandler):
    """POST /v1/traces and /v1/logs with JSON bodies only. Bodies are never logged, echoed or kept."""

    server_version = 'tokenscope'
    sys_version = ''
    timeout = 10  # a stalled client cannot hold a thread (per socket operation; the body also has READ_DEADLINE)

    def handle(self):
        """At most MAX_HANDLERS requests at once; more get 503 without being parsed."""
        if not self.server.slots.acquire(blocking=False):
            self.close_connection, self.request_version, self.requestline, self.command = True, 'HTTP/1.1', '', 'POST'
            try:
                self.connection.settimeout(0.5)
                self.connection.recv(65536)  # drain the request so closing does not reset the reply
                self._send(503, {'error': 'too many requests'})
            except OSError:
                pass
            return
        try:
            super().handle()
        finally:
            self.server.slots.release()

    def send_error(self, code, message=None, explain=None):
        """JSON only, and never the method or request line (the stdlib HTML page repeats them)."""
        self.close_connection = True
        # A malformed request line can leave request_version at 'HTTP/0.9' (Python 3.11), which
        # suppresses the status line and headers; OTLP is HTTP/1.x, so always answer with a status line.
        self.request_version = 'HTTP/1.1'
        self._send(code, {'error': ERRORS.get(code, 'bad request')})

    def log_message(self, *args):
        """Silence the default access log (it would print request lines); counts are logged by do_POST."""

    def _send(self, code, body=None, allow=None):
        data = json.dumps({} if body is None else body).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        if allow:
            self.send_header('Allow', allow)
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _refuse(self, code, why):
        """Reject before reading the body. A small unread body is discarded first (bounded), because closing a socket
        with unread data can reset the connection and lose this response."""
        length = self.headers.get('Content-Length', '')
        if length.isascii() and length.isdigit() and len(length) <= 15:
            self.rfile.read(min(int(length), 65536))
        self._send(code, {'error': why})

    def _not_allowed(self):
        self._send(405, {'error': 'method not allowed'}, allow='POST')

    do_GET = do_HEAD = do_OPTIONS = do_PUT = do_DELETE = do_PATCH = _not_allowed

    def do_POST(self):
        try:
            self._post()
        except Exception:  # last resort: the thread must answer, and nothing from the request is echoed
            self.close_connection = True
            try:
                self._send(500, {'error': 'internal error'})
            except OSError:
                pass

    def _read_body(self, length):
        """Exactly ``length`` bytes, or fewer at EOF; TimeoutError (an OSError) once READ_DEADLINE has passed."""
        deadline, chunks, got = time.monotonic() + READ_DEADLINE, [], 0
        while got < length:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.connection.settimeout(min(self.timeout, left))
            chunk = self.rfile.read1(min(65536, length - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        return b''.join(chunks)

    def _post(self):
        signal = PATHS.get(self.path)
        h = self.headers
        content_type = h.get('Content-Type', '')
        params = [p.strip().lower() for p in content_type.split(';')[1:] if p.strip()]
        length = h.get('Content-Length', '')
        if _host_name(h.get('Host', '')) not in LOOPBACK:
            return self._refuse(403, 'host not allowed')
        if h.get('Origin') is not None:  # exporters never send one; a browser always does
            return self._refuse(403, 'origin not allowed')
        if signal is None:
            return self._refuse(404, 'not found')
        if (h.get('Content-Encoding') or 'identity').strip().lower() != 'identity':
            return self._refuse(415, 'content encoding not supported')
        if (content_type.partition(';')[0].strip().lower() != 'application/json'
                or not all(p.startswith('charset=') for p in params)):
            return self._refuse(415, 'only application/json is supported (protobuf is not)')
        if h.get('Transfer-Encoding') or not length:
            return self._refuse(411, 'Content-Length required')
        if not length.isascii() or not length.isdigit():
            return self._refuse(400, 'bad Content-Length')
        if len(length) > 15:
            return self._refuse(413, 'body too large')
        if int(length) > self.server.max_bytes:
            return self._refuse(413, 'body too large')
        try:
            body = self._read_body(int(length))
            doc = json.loads(body) if len(body) == int(length) else None
        except OSError:
            self.close_connection = True
            return None
        except (ValueError, RecursionError):
            doc = None
        if type(doc) is not dict:
            return self._send(400, {'error': 'body is not an OTLP/JSON object'})
        try:
            with self.server.write_lock:  # one writer at a time: no 'database is locked' or first-write races
                result = ingest([doc], self.server.agent, self.server.home, signal=signal)
        except (OSError, sqlite3.Error):
            return self._send(503, {'error': 'ledger not writable'})
        except ValueError:
            return self._send(500, {'error': 'ledger settings invalid'})
        self.server.log(f"tokenscope otlp-receiver: {signal} records {result['records']} mapped {result['mapped']} "
                        f"written {result['written']} duplicates {result['duplicates']} rejected {result['rejected']}")
        return self._send(200, {'partialSuccess': {REJECTED[signal]: result['rejected']}} if result['rejected'] else None)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != 'win32'  # on Windows SO_REUSEADDR lets another process share the port

    def server_bind(self):
        if sys.platform == 'win32' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, host, port, agent, home, max_bytes, log):
        if host.lower() not in LOOPBACK:
            raise ValueError('refusing to bind a non-loopback host (127.0.0.1, ::1 or localhost only)')
        if agent is not None and not sources.valid_agent(agent):
            raise ValueError('agent must match [a-z0-9][a-z0-9_-]{0,63} and not be a reserved device name')
        self.agent, self.home, self.max_bytes, self.log = agent, home, max_bytes, log
        self.write_lock, self.slots = threading.Lock(), threading.BoundedSemaphore(MAX_HANDLERS)
        self.address_family = socket.AF_INET6 if host == '::1' else socket.AF_INET
        super().__init__(('127.0.0.1' if host.lower() == 'localhost' else host, port), _Handler)


def run_receiver(args):
    """``tokenscope otlp-receiver``: foreground until Ctrl-C. Exit 0 after a clean stop, 3 when it cannot start."""
    def log(line):
        print(line, file=sys.stderr, flush=True)

    try:
        server = Server(args.host, args.port, args.agent, args.home, args.max_bytes, log)
    except (ValueError, OSError) as exc:
        print(f'tokenscope otlp-receiver: {exc if isinstance(exc, ValueError) else "cannot bind: " + type(exc).__name__}',
              file=sys.stderr)
        return 3
    host, port = server.server_address[:2]
    log(f'tokenscope otlp-receiver: listening on {host}:{port} (loopback only, JSON only; Ctrl-C to stop)')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    log('tokenscope otlp-receiver: stopped')
    return 0
