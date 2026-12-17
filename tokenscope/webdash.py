"""``tokenscope dashboard``: a standalone, read-only, loopback-only web page over every local ledger (docs/dashboard-standalone.md).

Hermes-independent: it reads the same ledgers as the CLI (Hermes profiles and ``agent:<name>`` ledgers such as Claude Code
or Codex) through ``dashboard_data``, the builders the Hermes tab uses. Hardening, all enforced on every request:

* bound to 127.0.0.1 only; the ``Host`` header must be ``127.0.0.1:<port>`` or ``localhost:<port>`` (DNS rebinding) and a
  present ``Origin`` must be the same origin;
* a per-run random token: the page needs ``?token=`` and ``/api/*`` needs the ``X-TokenScope-Token`` header (403 otherwise);
  static assets hold no data and need no token;
* GET and HEAD only (405), no CORS headers, a strict CSP, ``nosniff``, ``no-referrer``, ``no-store`` on the API;
* nothing from a request reaches the filesystem: static files are looked up by name in a table read at start-up, and
  ``source=`` must equal one of the known ledger names; the request line is never logged.
Errors carry a ``status`` and the exception class name only, never HTTP 500 or a traceback.
"""

import hmac
import html
import http.server
import json
import os
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import dashboard_data as dd
from . import sources
from .core import reader
from .ttlcache import TTLCache

WEB = Path(__file__).resolve().parent / 'web'
TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8'}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
CACHE_TTL = 30  # seconds a payload is fresh
CACHE_STALE = 300  # then served stale (with its age) while one background refresh recomputes it
ROUTE_CACHE_MAX = 256
SCAN_IDLE_GRACE = 5.0
MAX_HANDLERS = 16
HEADER_DEADLINE = 5.0  # seconds from accept to a fully read request line + headers (slowloris)
REVALIDATE_MIN = 5.0  # an unknown source re-reads the ledger list at most this often
TOKEN_HEADER = 'X-TokenScope-Token'
KNOWN_LABELS = {'agent:claude-code': 'Claude Code', 'agent:codex': 'Codex'}

# route -> (default days or None when the builder takes none, builder(home, only, days, now), cached)
ROUTES = {
    'overview': (7, lambda h, o, d, n: dd.overview(h, o, d, n), True),
    'models': (7, lambda h, o, d, n: dd.models(h, o, d, n), True),
    'sessions': (7, lambda h, o, d, n: dd.sessions(h, o, d, n), True),
    'trend': (14, lambda h, o, d, n: dd.trend(h, o, d, n), True),
    'anomalies': (28, lambda h, o, d, n: dd.anomalies_report(h, o, d, n), True),
    'tools': (7, lambda h, o, d, n: dd.tools(h, o, d, n), True),
    'waste': (7, lambda h, o, d, n: dd.waste(h, o, d, n), True),
    'optimise': (7, lambda h, o, d, n: dd.optimise(h, o, d, n), True),
    'recommendations': (7, lambda h, o, d, n: dd.recommendations(h, o, d, n, context=False), True),
    'context': (None, lambda h, o, d, n: dd.context(h, o, n), False),  # chat age moves with the clock: never cached
    'windows': (None, lambda h, o, d, n: dd.windows(h, o, n), True),
}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if epoch is not None else None


def _label(name):
    if name in KNOWN_LABELS:
        return KNOWN_LABELS[name]
    return 'Agent · ' + name[6:] if name.startswith('agent:') else 'Hermes · ' + name


def source_list(home):
    """[{id, kind, label, calls, first_call, last_call}] for every ledger that exists. Counts and times only."""
    out = []
    for name, d in sources.profile_dirs(home):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                n, lo, hi = db.execute("SELECT COUNT(*), MIN(started_at), MAX(started_at) FROM requests WHERE outcome = 'success' "
                                       "AND typeof(started_at) IN ('integer', 'real')").fetchone()
        except (OSError, sqlite3.Error):
            continue
        out.append(dict(id=name, kind='agent' if name.startswith('agent:') else 'hermes-profile', label=_label(name),
                        calls=n, first_call=_iso(lo), last_call=_iso(hi)))
    return out


def _sum(models, key):
    """(total over the models that reported `key`, calls that did not). None when no model reported it: unknown, not 0."""
    vals = [m[key] for m in models if m.get(key) is not None]
    return (sum(vals) if vals else None), sum((m.get('unknown_rows') or {}).get(key, 0) for m in models)


def headline(models):
    """Totals across the model rows for the headline numbers. `unknown_rows` = calls that did not report the field."""
    rows = models['models']
    out = {}
    for key in ('input_tokens', 'output_tokens', 'cached_input_tokens'):
        value, unknown = _sum(rows, key)
        out[key] = dict(value=value, unknown_rows=unknown)
    both = [m for m in rows if m.get('input_tokens') is not None and m.get('cached_input_tokens') is not None]
    i, c = sum(m['input_tokens'] for m in both), sum(m['cached_input_tokens'] for m in both)
    out['cache_read_share'] = round(c / i, 3) if i else None  # only models that reported both: same population
    out.update(calls=models['calls'], weighted=models['weighted'], weighted_unknown_rows=models['weighted_unknown_rows'])
    return out


class _Busy:
    """Counts running computations; SCAN_IDLE_GRACE after the last one the shared ledger scans are dropped, so an idle
    dashboard holds none (the route payloads stay cached for their own TTL)."""

    def __init__(self):
        self.n, self.timer, self.lock = 0, None, threading.Lock()

    def __enter__(self):
        with self.lock:
            self.n += 1
            if self.timer:
                self.timer.cancel()
                self.timer = None

    def __exit__(self, *exc):
        with self.lock:
            self.n -= 1
            if self.n == 0 and self.timer is None:
                self.timer = threading.Timer(SCAN_IDLE_GRACE, self._release)
                self.timer.daemon = True
                self.timer.start()

    def _release(self):
        with self.lock:
            self.timer = None
            if self.n == 0:
                sources.scan_cache_clear()

    def stop(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None


_scan_lock = threading.Lock()
_scan_users = 0  # refcounted: overlapping Services restore the original TTL once, when the last one closes
_scan_saved = 0


def _scan_acquire():
    global _scan_users, _scan_saved
    with _scan_lock:
        if _scan_users == 0:
            _scan_saved = sources.SCAN_TTL
            sources.SCAN_TTL = CACHE_TTL  # routes of one page load share one ledger scan
        _scan_users += 1


def _scan_release():
    global _scan_users
    with _scan_lock:
        _scan_users -= 1
        if _scan_users == 0:
            sources.SCAN_TTL = _scan_saved
            sources.scan_cache_clear()


class Service:
    """Scope resolution, validation, the route cache and the status semantics. No HTTP in here (testable alone)."""

    def __init__(self, home, now=time.time):
        self.home, self.now = Path(home), now
        self.cache = TTLCache(ttl=CACHE_TTL, max_entries=ROUTE_CACHE_MAX, name='web-routes', stale=CACHE_STALE)
        self.busy = _Busy()
        self.refresher = ThreadPoolExecutor(max_workers=1, thread_name_prefix='tokenscope-refresh')
        self._revalidated = float('-inf')
        self._closed = False
        _scan_acquire()  # the scan API has no per-call TTL: a scoped, refcounted override of the module global

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.refresher.shutdown(wait=False, cancel_futures=True)
        self.busy.stop()
        _scan_release()

    def _background(self, fn):
        def run():
            with self.busy:
                fn()
        self.refresher.submit(run)

    def sources(self, refresh=False):
        key = ('sources', str(self.home))
        with self.busy:
            if refresh:
                self.cache.invalidate(key)  # get_or_compute alone would serve a still-fresh entry
                return self.cache.get_or_compute(key, lambda: self._sources())
            return self.cache.get_or_refresh(key, lambda: self._sources(), self._background)[0]

    def _sources(self):
        return dict(status='ok', sources=source_list(self.home))

    def handle(self, route, query):
        """-> (HTTP status, payload). Input errors are 400; everything that fails inside a builder is 200 + status 'error'."""
        try:
            if route == 'sources':
                return 200, self.sources(refresh=_flag(query, 'refresh'))
            if route not in ROUTES:
                return 404, dict(status='error', issues=['unknown route'])
            default_days, build, cached = ROUTES[route]
            source = _last(query, 'source')
            known = [s['id'] for s in self.sources()['sources']]
            if source not in (None, '') and source not in known:  # compared, never used as a path
                if time.monotonic() - self._revalidated >= REVALIDATE_MIN:  # a ledger may be newer than the cache
                    self._revalidated = time.monotonic()
                    known = [s['id'] for s in self.sources(refresh=True)['sources']]
                if source not in known:
                    return 400, dict(status='error', issues=['unknown source'])
            only = [source] if source else None
            days = None
            if default_days is not None:
                raw = _last(query, 'days')
                if raw is None or raw == '':
                    days = default_days
                elif raw.isascii() and raw.lstrip('-').isdigit() and len(raw) <= 6:
                    days = dd.clamp_days(raw)
                else:
                    return 400, dict(status='error', issues=['days must be an integer'])
            scope = dict(source=source or None, label=_label(source) if source else 'All agents')
            if not known or not any((d / 'tokenscope' / 'ledger.sqlite3').is_file() for n, d in sources.profile_dirs(self.home, only)):
                return 200, dict(status='missing', scope=scope, issues=['no ledger found for this scope'])
            return 200, self._compute(route, only, days, scope, _flag(query, 'refresh'), build, cached)
        except Exception as exc:  # health: allow BLE001 -- the message may hold paths; class name only
            return 200, dict(status='error', issues=[f'{route} raised {type(exc).__name__}'])

    def _compute(self, route, only, days, scope, refresh, build, cached):
        def compute():
            out = dict(build(self.home, only, days, self.now()), status='ok', scope=scope)
            if route == 'models':
                out['totals'] = headline(out)
            return out
        with self.busy:
            if not cached:
                return compute()
            key = (route, str(self.home), tuple(only or ()), days)
            if refresh:
                self.cache.invalidate(key)  # refresh=1 must recompute, not serve a fresh cached payload
                return self.cache.get_or_compute(key, compute)
            out, age = self.cache.get_or_refresh(key, compute, self._background)
            return dict(out, data_age_s=round(age)) if age >= CACHE_TTL else out


def _last(query, key):
    vals = query.get(key)
    return vals[-1] if vals else None


def _flag(query, key):
    return _last(query, key) in ('1', 'true')


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'tokenscope'
    sys_version = ''
    timeout = 10  # a stalled client cannot hold a thread

    def handle(self):
        if not self.server.slots.acquire(blocking=False):  # more than MAX_HANDLERS at once: refuse without parsing
            try:
                self.connection.settimeout(0.5)
                self.connection.recv(65536)
                self.connection.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            return
        # total wall-clock budget for the request line + headers: the per-recv timeout alone lets a byte every few seconds hold a slot
        self._deadline = threading.Timer(HEADER_DEADLINE, self._abort)
        self._deadline.daemon = True
        self._deadline.start()
        try:
            super().handle()
        finally:
            self._deadline.cancel()
            self.server.slots.release()

    def _abort(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self._deadline.cancel()  # fully read (or rejected): the deadline has done its job

    def log_message(self, *args):
        """Silent: the default log prints the request line, and the page URL carries the token."""

    def send_error(self, code, message=None, explain=None):  # parser-level errors: JSON, never echoing the request
        self.close_connection = True
        self.request_version = 'HTTP/1.1'
        self._send(code, dict(status='error', issues=[http.HTTPStatus(code).phrase.lower()]))

    def _send(self, code, body, ctype='application/json', cache='no-store', allow=None):
        data = json.dumps(body, separators=(',', ':')).encode() if not isinstance(body, bytes) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        if allow:
            self.send_header('Allow', allow)
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _text(self, code, text):
        self._send(code, text.encode(), 'text/plain; charset=utf-8')

    def _not_allowed(self):
        self._send(405, dict(status='error', issues=['method not allowed']), allow='GET, HEAD')

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._get()
        except Exception:  # last resort: answer, echo nothing from the request
            self.close_connection = True
            try:
                self._send(500, dict(status='error', issues=['internal error']))
            except OSError:
                pass

    def _allowed_host(self):
        port = self.server.server_address[1]
        host = (self.headers.get('Host') or '').lower()
        if len(self.headers.get_all('Host') or ()) != 1 or host not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            return False
        origin = self.headers.get('Origin')
        return origin is None or origin.lower() in (f'http://127.0.0.1:{port}', f'http://localhost:{port}')

    def _get(self):
        if not self._allowed_host():
            return self._text(403, 'host not allowed')
        url = urlsplit(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        path = url.path
        token = self.server.token
        if path == '/' or path == '/index.html':
            if not hmac.compare_digest((_last(query, 'token') or '').encode(), token.encode()):
                return self._text(403, 'open the URL that `tokenscope dashboard` printed: it carries this run\'s token')
            return self._send(200, self.server.files['index.html'], TYPES['.html'], cache='no-cache')
        if path.startswith('/api/'):
            if not hmac.compare_digest((self.headers.get(TOKEN_HEADER) or '').encode(), token.encode()):
                return self._send(403, dict(status='error', issues=['token required']))
            code, body = self.server.service.handle(path[5:], query)
            return self._send(code, body)
        if path.startswith('/static/') and path[8:] in self.server.files and path[8:] != 'index.html':
            name = path[8:]  # a table lookup: the request never becomes a filesystem path
            return self._send(200, self.server.files[name], TYPES[Path(name).suffix], cache='no-cache')
        return self._send(404, dict(status='error', issues=['not found']))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != 'win32'  # on Windows SO_REUSEADDR lets another process share the port

    def server_bind(self):
        if sys.platform == 'win32' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, home, port=0, now=time.time):
        self.files = {p.name: p.read_bytes() for p in WEB.iterdir() if p.is_file() and p.suffix in TYPES} if WEB.is_dir() else {}
        if 'index.html' not in self.files:
            raise FileNotFoundError('the dashboard files (tokenscope/web) are missing from this install')
        self.token = secrets.token_urlsafe(32)
        self.service = Service(home, now)
        self.slots = threading.BoundedSemaphore(MAX_HANDLERS)
        super().__init__(('127.0.0.1', port), _Handler)

    def url(self, source=None, days=None):
        q = urlencode([('token', self.token)] + ([('days', days)] if days else []) + ([('source', source)] if source else []))
        return f'http://127.0.0.1:{self.server_address[1]}/?{q}'

    def server_close(self):
        super().server_close()
        self.service.close()


def _write_launcher(url):
    """(dir, file): a private (0700 dir, 0600 file) redirect page, so the token never appears on a browser's command line."""
    d = tempfile.mkdtemp(prefix='tokenscope-dash-')  # mkdtemp is 0700
    path = os.path.join(d, 'open.html')
    page = f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={html.escape(url)}"><a href="{html.escape(url)}">Open the TokenScope dashboard</a>'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(page)
    return d, path


def run(args):
    """``tokenscope dashboard``: foreground until Ctrl-C. Exit 0 after a clean stop, 3 when it cannot start."""
    home = sources.hermes_home(args.home)
    try:
        server = Server(home, args.port)
    except (OSError, FileNotFoundError) as exc:
        print(f'tokenscope dashboard: cannot start ({type(exc).__name__}: {exc if isinstance(exc, FileNotFoundError) else "bind failed"})',
              file=sys.stderr)
        return 3
    url = server.url(days=args.days)
    print(f'tokenscope dashboard: reading {home}\n'
          f'  {url}\n'
          '  loopback only, read-only, this run\'s token is in the URL. Ctrl-C to stop.', flush=True)
    launcher = None
    if not args.no_open:
        try:
            launcher = _write_launcher(url)
        except OSError as exc:
            print(f'tokenscope dashboard: could not open a browser ({type(exc).__name__}); open the URL above',
                  file=sys.stderr)
        else:
            threading.Thread(target=webbrowser.open, args=(Path(launcher[1]).as_uri(),), daemon=True).start()
            if sys.platform.startswith('linux'):  # snap/Flatpak browsers cannot read /tmp files
                print('  If the browser shows "file not found" (snap or Flatpak browser), open the URL above.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if launcher:
            shutil.rmtree(launcher[0], ignore_errors=True)
    print('tokenscope dashboard: stopped', file=sys.stderr)
    return 0
