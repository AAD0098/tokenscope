"""tokenscope dashboard: the standalone, loopback-only web page (tokenscope/webdash.py, docs/dashboard-standalone.md)."""
import http.client
import json
import re
import socket
import sys
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from tokenscope import sdk, webdash
from tokenscope.cli import build_parser, main

ROOT = Path(__file__).resolve().parents[1]
ROUTES = ('overview', 'models', 'sessions', 'trend', 'anomalies', 'tools', 'waste', 'optimise', 'recommendations', 'context', 'windows')


@pytest.fixture(scope='module')
def home(tmp_path_factory):
    h = tmp_path_factory.mktemp('webdash-home') / 'home'
    assert main(['demo', '--out', str(h), '--seed', '3']) == 0
    now = time.time()
    sdk.record_many([dict(agent='claude-code', event_id=f'cc-{i}', outcome='success', started_at=now - i * 600, model='claude-test',
                          session_id=f'sess-{i // 5}', input_tokens=20000 + i, output_tokens=300, cached_input_tokens=15000,
                          cache_write_tokens=0) for i in range(40)], h)
    return h


class Live:
    def __init__(self, home):
        self.server = webdash.Server(home, 0)
        self.port = self.server.server_address[1]
        self.token = self.server.token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def req(self, path, method='GET', headers=None, token=True, host=None):
        h = dict(headers or {})
        if token:
            h.setdefault(webdash.TOKEN_HEADER, self.token)
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=20)
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        c.putheader('Host', f'127.0.0.1:{self.port}' if host is None else host)
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def api(self, route, **kw):
        r, body = self.req(f'/api/{route}', **kw)
        return r.status, json.loads(body)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope='module')
def live(home):
    s = Live(home)
    yield s
    s.stop()


def test_binds_loopback_only(live):
    assert live.server.server_address[0] == '127.0.0.1'


def test_page_needs_the_token(live):
    assert live.req('/', token=False)[0].status == 403
    assert live.req('/?token=wrong', token=False)[0].status == 403
    assert live.req('/?token=', token=False)[0].status == 403
    r, body = live.req(f'/?token={live.token}', token=False)
    assert r.status == 200 and b'<title>TokenScope dashboard</title>' in body


def test_api_needs_the_token_header(live):
    assert live.api('models', token=False)[0] == 403
    assert live.api('models', headers={webdash.TOKEN_HEADER: 'wrong'}, token=False)[0] == 403
    r, _ = live.req(f'/api/models?token={live.token}', token=False)  # a query token is not accepted for the API
    assert r.status == 403
    assert live.api('models')[0] == 200


@pytest.mark.parametrize('host', ['evil.example', 'evil.example:1', '127.0.0.1', '127.0.0.1:1', 'localhost', '', '[::1]:80'])
def test_wrong_host_rejected(live, host):
    assert live.req(f'/?token={live.token}', host=host)[0].status == 403
    assert live.req('/api/sources', host=host)[0].status == 403


def test_localhost_host_and_origin(live):
    assert live.req('/api/sources', host=f'localhost:{live.port}')[0].status == 200
    ok = {'Origin': f'http://127.0.0.1:{live.port}'}
    assert live.req('/api/sources', headers=ok)[0].status == 200
    assert live.req('/api/sources', headers={'Origin': 'https://evil.example'})[0].status == 403


@pytest.mark.parametrize('method', ['POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS'])
def test_only_get_and_head(live, method):
    r, _ = live.req('/api/sources', method=method)
    assert r.status == 405 and r.getheader('Allow') == 'GET, HEAD'
    assert live.req('/', method=method, token=False)[0].status == 405  # before any token check


def test_head_has_no_body(live):
    r, body = live.req('/api/sources', method='HEAD')
    assert r.status == 200 and body == b'' and int(r.getheader('Content-Length')) > 0


def test_no_cors_headers_and_security_headers(live):
    for path, tok in (('/api/sources', True), (f'/?token={live.token}', False), ('/static/app.js', False), ('/nothing', False)):
        r, _ = live.req(path, token=tok)
        names = {k.lower() for k, _ in r.getheaders()}
        assert not {n for n in names if n.startswith('access-control')}
        assert r.getheader('X-Content-Type-Options') == 'nosniff'
        assert r.getheader('Referrer-Policy') == 'no-referrer'
        csp = r.getheader('Content-Security-Policy')
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and 'unsafe' not in csp and 'http' not in csp
    assert live.req('/api/sources')[0].getheader('Cache-Control') == 'no-store'


def test_sources(live):
    status, d = live.api('sources')
    assert status == 200 and d['status'] == 'ok'
    by = {s['id']: s for s in d['sources']}
    assert {'default', 'coder', 'reviewer', 'agent:claude-code'} <= set(by)
    cc = by['agent:claude-code']
    assert cc == dict(id='agent:claude-code', kind='agent', label='Claude Code', calls=40, first_call=cc['first_call'], last_call=cc['last_call'])
    assert by['coder']['kind'] == 'hermes-profile' and by['coder']['label'] == 'Hermes \u00b7 coder'
    assert all(set(s) == {'id', 'kind', 'label', 'calls', 'first_call', 'last_call'} for s in d['sources'])
    assert str(live.server.service.home) not in json.dumps(d)  # no paths


@pytest.mark.parametrize('route', ROUTES)
def test_each_route_ok_on_the_demo_home(live, route):
    for q in ('', '?source=agent:claude-code', '?source=coder'):
        status, d = live.api(route + q)
        assert status == 200 and d['status'] == 'ok', (route, q, d)
        assert str(live.server.service.home) not in json.dumps(d)
    assert live.api(route)[1]['scope'] == dict(source=None, label='All agents')


def test_default_scope_is_all_sources_and_source_narrows(live):
    _, everything = live.api('models?days=7')
    _, one = live.api('models?days=7&source=agent:claude-code')
    assert one['calls'] == 40 and everything['calls'] > one['calls']
    assert one['scope'] == dict(source='agent:claude-code', label='Claude Code')
    assert {m['model'] for m in one['models']} == {'claude-test'}


@pytest.mark.parametrize('source', ['nope', 'agent:nope', '../x', '..%2f..%2fetc', 'C:\\Windows', '/etc/passwd', 'default/../coder', 'CODER'])
def test_unknown_source_rejected(live, source):
    from urllib.parse import quote
    status, d = live.api('models?source=' + quote(source, safe='%'))
    assert status == 400 and d == dict(status='error', issues=['unknown source'])


def test_days_validation_and_clamp(live):
    assert live.api('models?days=abc')[0] == 400
    assert live.api('models?days=1e9')[0] == 400
    assert live.api('models?days=0')[1]['days'] == 1
    assert live.api('models?days=999')[1]['days'] == 90


def test_unknown_route_is_404_json(live):
    status, d = live.api('shell')
    assert status == 404 and d['status'] == 'error'


def test_builder_failure_is_status_error_with_class_name_only(home, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError(f'secret path {home}')
    monkeypatch.setattr(webdash.dd, 'models', boom)
    svc = webdash.Service(home)
    status, d = svc.handle('models', {})
    assert status == 200 and d == dict(status='error', issues=['models raised RuntimeError'])
    svc.close()


def test_missing_home_reports_missing_not_zero(tmp_path):
    live = Live(tmp_path)
    try:
        assert live.api('sources')[1] == dict(status='ok', sources=[])
        status, d = live.api('models')
        assert status == 200 and d['status'] == 'missing' and 'calls' not in d
    finally:
        live.stop()


def test_headline_unknown_is_not_zero():
    models = dict(calls=2, weighted=None, weighted_unknown_rows=2, models=[
        dict(input_tokens=None, output_tokens=None, cached_input_tokens=None, unknown_rows=dict(input_tokens=2, output_tokens=2, cached_input_tokens=2))])
    h = webdash.headline(models)
    assert h['input_tokens'] == dict(value=None, unknown_rows=2) and h['cache_read_share'] is None and h['weighted'] is None


def test_route_payloads_are_cached(home):
    svc = webdash.Service(home)
    svc.handle('models', {})
    before = svc.cache.stats()
    svc.handle('models', {})
    after = svc.cache.stats()
    assert after['misses'] == before['misses'] and after['hits'] > before['hits']
    svc.close()


def test_static_files_served_by_name_only(live):
    r, body = live.req('/static/app.js', token=False)
    assert r.status == 200 and r.getheader('Content-Type').startswith('text/javascript') and body.startswith(b'//')
    r, _ = live.req('/static/app.css', token=False)
    assert r.status == 200 and r.getheader('Content-Type').startswith('text/css')
    for path in ('/static/index.html', '/static/', '/static', '/static/../webdash.py', '/static/%2e%2e/webdash.py', '/static/..%2fwebdash.py',
                 '/static/..\\webdash.py', '/static/web/app.js', '/static/app.js/', '/static/__init__.py', '/webdash.py', '//static/../x',
                 '/static/app.js%00.png'):
        assert live.req(path, token=False)[0].status == 404, path


def test_files_are_self_contained():
    web = ROOT / 'tokenscope' / 'web'
    assert sorted(p.name for p in web.iterdir()) == ['app.css', 'app.js', 'index.html']
    html = (web / 'index.html').read_text(encoding='utf-8')
    assert '<script>' not in html and not re.search(r'\son\w+=', html) and 'style=' not in html
    for p in web.iterdir():
        text = p.read_text(encoding='utf-8').replace('http://www.w3.org/2000/svg', '')
        assert 'http://' not in text and 'https://' not in text and '@import' not in text and 'innerHTML' not in text, p.name
        assert 'fetch(' not in text or p.name == 'app.js'
    assert 'url(' not in (web / 'app.css').read_text(encoding='utf-8')


def test_request_urls_and_token_are_never_logged(home, capsys):
    live = Live(home)
    try:
        live.req(f'/?token={live.token}', token=False)
        live.api('models?source=coder')
        live.req('/missing?token=' + live.token, token=False)
    finally:
        live.stop()
    out = capsys.readouterr()
    assert live.token not in out.out + out.err and 'GET' not in out.out + out.err


def test_cli_wiring_and_package_data():
    args = build_parser().parse_args(['dashboard', '--no-open', '--port', '0', '--days', '14'])
    assert (args.command, args.port, args.no_open, args.days) == ('dashboard', 0, True, 14)
    doc = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    data = doc['tool']['setuptools']['package-data']['tokenscope']
    assert 'web/*' in data and 'build-system' not in doc
    import fnmatch
    assert all(any(fnmatch.fnmatch('web/' + n, g) for g in data) for n in ('index.html', 'app.js', 'app.css'))


def test_run_binds_loopback_and_stops_on_ctrl_c(home, monkeypatch, capsys):
    opened = []
    done, seen = threading.Event(), {}

    def fake_open(uri):  # runs on the opener thread while the (fake) server is "running"
        opened.append(uri)
        path = Path(urlsplit(uri).path.lstrip('/')) if urlsplit(uri).netloc == '' and ':' in uri[8:10] else Path(unquote(urlsplit(uri).path))
        seen['file'] = path
        seen['text'] = path.read_text(encoding='utf-8')
        seen['dir_mode'] = path.parent.stat().st_mode & 0o777
        seen['file_mode'] = path.stat().st_mode & 0o777
        done.set()

    def fake_serve(self, *a):
        assert done.wait(10)  # deterministic: the opener has run before the server "stops"
        raise KeyboardInterrupt
    monkeypatch.setattr(webdash.webbrowser, 'open', fake_open)
    monkeypatch.setattr(webdash.Server, 'serve_forever', fake_serve)
    assert main(['dashboard', '--home', str(home), '--port', '0']) == 0
    out = capsys.readouterr()
    assert 'http://127.0.0.1:' in out.out and '?token=' in out.out and 'stopped' in out.err
    token = re.search(r'token=([\w-]+)', out.out).group(1)
    assert opened[0].startswith('file:') and 'token=' not in opened[0]  # nothing secret on the browser's command line
    assert f'?token={token}' in seen['text'] and 'http://127.0.0.1:' in seen['text']  # the redirect page holds it
    if sys.platform != 'win32':
        assert seen['dir_mode'] == 0o700 and seen['file_mode'] == 0o600
    assert not seen['file'].exists() and not seen['file'].parent.exists()  # removed on stop
    assert main(['dashboard', '--home', str(home), '--port', '0', '--no-open']) == 0


def test_rejections_null_origin_missing_duplicate_and_trailing_dot_host(live):
    assert live.req('/api/sources', headers={'Origin': 'null'})[0].status == 403
    assert live.req('/api/sources', host=f'localhost.:{live.port}')[0].status == 403

    def raw(request):
        with socket.create_connection(('127.0.0.1', live.port), timeout=10) as s:
            s.sendall(request)
            data = b''
            while chunk := s.recv(4096):
                data += chunk
        return int(data.split(b' ', 2)[1])
    tok = f'{webdash.TOKEN_HEADER}: {live.token}\r\n'.encode()
    assert raw(b'GET /api/sources HTTP/1.0\r\n' + tok + b'\r\n') == 403  # no Host
    h = f'Host: 127.0.0.1:{live.port}\r\n'.encode()
    assert raw(b'GET /api/sources HTTP/1.1\r\n' + h + tok + b'\r\n') == 200  # control: the same request with one Host
    assert raw(b'GET /api/sources HTTP/1.1\r\n' + h + h + tok + b'\r\n') == 403  # duplicate Host


def test_slow_header_client_is_cut_off_by_a_total_deadline(live, monkeypatch):
    monkeypatch.setattr(webdash, 'HEADER_DEADLINE', 1.0)
    t0 = time.monotonic()
    with socket.create_connection(('127.0.0.1', live.port), timeout=10) as s:
        try:
            s.sendall(b'GET / HTTP/1.1\r\n')
            for _ in range(20):  # a byte every 0.3 s: each recv is far inside the per-recv timeout
                time.sleep(0.3)
                s.sendall(b'X')
        except OSError:
            pass
        s.settimeout(5)
        try:
            while s.recv(4096):
                pass
        except OSError:
            pass
    assert time.monotonic() - t0 < 4
    assert live.api('sources')[0] == 200  # the slot was freed and a normal request works


def test_service_scopes_and_restores_scan_ttl(home, monkeypatch):
    monkeypatch.setattr(webdash, '_scan_users', 0)  # the module-scoped live server holds its own reference
    before = webdash.sources.SCAN_TTL
    svc = webdash.Service(home)
    assert webdash.sources.SCAN_TTL == webdash.CACHE_TTL
    svc.close()
    assert webdash.sources.SCAN_TTL == before


def test_overlapping_services_restore_scan_ttl_when_the_last_closes(home, monkeypatch):
    monkeypatch.setattr(webdash, '_scan_users', 0)  # the module-scoped live server holds its own reference
    before = webdash.sources.SCAN_TTL
    a, b = webdash.Service(home), webdash.Service(home)
    a.close()  # closed in creation order, not LIFO
    assert webdash.sources.SCAN_TTL == webdash.CACHE_TTL  # b still needs the shared scan
    b.close()
    a.close()  # idempotent: a second close must not release twice
    assert webdash.sources.SCAN_TTL == before


def test_unknown_source_revalidation_is_rate_limited(home, monkeypatch):
    svc = webdash.Service(home)
    calls = []
    real = webdash.Service._sources
    monkeypatch.setattr(webdash.Service, '_sources', lambda self: calls.append(1) or real(self))
    svc.sources()
    for _ in range(5):
        assert svc.handle('models', {'source': ['agent:nope']})[0] == 400
    assert len(calls) == 2  # the first list, then one revalidation for five bogus requests
    svc.close()


def test_run_survives_a_launcher_failure(home, monkeypatch, capsys):
    def boom(url):
        raise PermissionError('denied')
    monkeypatch.setattr(webdash, '_write_launcher', boom)
    monkeypatch.setattr(webdash.webbrowser, 'open', lambda uri: pytest.fail('nothing to open'))
    monkeypatch.setattr(webdash.Server, 'serve_forever', lambda self, *a: (_ for _ in ()).throw(KeyboardInterrupt))
    assert main(['dashboard', '--home', str(home), '--port', '0']) == 0
    out = capsys.readouterr()
    assert 'could not open a browser (PermissionError)' in out.err and '?token=' in out.out and 'denied' not in out.err


def test_cache_read_share_uses_models_reporting_both():
    row = lambda i, c: dict(input_tokens=i, cached_input_tokens=c, output_tokens=1, unknown_rows={})
    models = dict(calls=3, weighted=None, weighted_unknown_rows=0, models=[row(100, 50), row(1000, None), row(None, 30)])
    assert webdash.headline(models)['cache_read_share'] == 0.5
    models['models'] = [row(1000, None), row(None, 30)]
    assert webdash.headline(models)['cache_read_share'] is None


def test_refresh_flag_bypasses_the_cache(home):
    svc = webdash.Service(home)
    svc.handle('models', {})
    svc.handle('models', {})
    misses = svc.cache.stats()['misses']
    svc.handle('models', {'refresh': ['1']})
    assert svc.cache.stats()['misses'] == misses + 1  # recomputed although the entry was fresh
    svc.close()


def test_unknown_source_revalidates_the_ledger_list_once(home, tmp_path):
    h = tmp_path / 'home'
    assert main(['demo', '--out', str(h), '--seed', '3']) == 0
    svc = webdash.Service(h)
    assert 'agent:late' not in [s['id'] for s in svc.sources()['sources']]
    sdk.record_many([dict(agent='late', event_id='l-1', outcome='success', started_at=time.time() - 60, model='m',
                          input_tokens=10, output_tokens=1)], h)
    status, d = svc.handle('models', {'source': ['agent:late']})  # created after the list was cached
    assert status == 200 and d['status'] == 'ok' and d['calls'] == 1
    assert svc.handle('models', {'source': ['agent:nope']})[0] == 400
    svc.close()


def test_url_quotes_the_source(home):
    server = webdash.Server(home, 0)
    try:
        assert 'source=agent%3Aa%26b%3D1' in server.url(source='agent:a&b=1', days=7)
    finally:
        server.server_close()


def test_days_bounded_in_the_cli(capsys):
    assert build_parser().parse_args(['dashboard', '--days', '90']).days == 90
    for bad in ('91', '0', '-3'):
        with pytest.raises(SystemExit):
            build_parser().parse_args(['dashboard', '--days', bad])
