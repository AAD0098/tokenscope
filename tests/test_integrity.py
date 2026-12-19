"""Instrument integrity (Step 1): TTL split, model at write time, --db scoping, error text, shim check, study mode,
price sheet. Every ledger lives under tmp_path; nothing reads a real one."""
import csv
import io
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from tokenscope import claudecode, cli, core, diagnose, export, prices, sdk
from tokenscope.cli import main
from tokenscope.core import record

NOW = time.time()


def event(**kw):
    return {'agent': 'tester', 'event_id': kw.pop('event_id', 'e1'), 'outcome': 'success', 'started_at': NOW - 60,
            'model': 'claude-sonnet-5-5', 'input_tokens': 1000, 'output_tokens': 10, 'cached_input_tokens': 300,
            'cache_write_tokens': 200, **kw}


def rows(path, cols='*'):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(f'SELECT {cols} FROM requests ORDER BY started_at, event_id')]


# --- schema 4 and the TTL split ------------------------------------------------------------------------------------

def test_v3_ledger_upgrades_in_place_and_split_stays_null(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    record(path, 'post_api_request', {'api_request_id': 'old', 'started_at': NOW, 'model': 'm'})
    with closing(sqlite3.connect(path)) as db:  # turn it back into what 0.9 wrote
        for col in core.SPLIT_COLUMNS:
            db.execute(f'ALTER TABLE requests DROP COLUMN {col}')
        db.execute('DROP TABLE ledger_meta')
        db.execute('PRAGMA user_version = 3')
        db.commit()
    assert record(path, 'post_api_request', {'api_request_id': 'new', 'started_at': NOW + 1, 'model': 'm'})
    got = rows(path)
    assert [r['request_id'] for r in got] == ['old', 'new']
    assert all(r[c] is None for r in got for c in core.SPLIT_COLUMNS)  # unknown, never 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == core.LEDGER_SCHEMA_VERSION == 4


def test_this_code_refuses_a_schema_5_ledger_it_does_not_know(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    record(path, 'post_api_request', {'api_request_id': 'a', 'started_at': NOW})
    with closing(sqlite3.connect(path)) as db:
        db.execute(f'PRAGMA user_version = {core.LEDGER_SCHEMA_VERSION + 1}')
    with pytest.raises(core.LedgerTooNew):
        record(path, 'post_api_request', {'api_request_id': 'b', 'started_at': NOW})


def test_sdk_records_split_and_enforces_the_total(tmp_path):
    home = tmp_path / 'h'
    assert sdk.record(event(cache_write_5m_tokens=50, cache_write_1h_tokens=150), home)
    assert sdk.record(event(event_id='e2', cache_write_5m_tokens=None), home)
    with pytest.raises(ValueError, match='must equal cache_write_tokens'):
        sdk.validate(event(cache_write_5m_tokens=50, cache_write_1h_tokens=100))
    with pytest.raises(ValueError):
        sdk.validate(event(cache_write_5m_tokens=-1))
    a, b = rows(sdk.ledger_path(home, 'tester'))
    assert (a['cache_write_5m_tokens'], a['cache_write_1h_tokens'], a['cache_write_tokens']) == (50, 150, 200)
    assert (b['cache_write_5m_tokens'], b['cache_write_1h_tokens']) == (None, None)


def transcript(tmp_path, usage_extra, mid='m1'):
    d = tmp_path / 'projects' / 'p'
    d.mkdir(parents=True, exist_ok=True)
    line = {'type': 'assistant', 'sessionId': 's', 'requestId': 'r-' + mid, 'timestamp': '2026-12-01T10:00:00.000Z',
            'message': {'id': mid, 'model': 'claude-sonnet-5-5', 'content': [],
                        'usage': {'input_tokens': 2, 'cache_read_input_tokens': 100, 'cache_creation_input_tokens': 10,
                                  'output_tokens': 5, **usage_extra}}}
    (d / 's.jsonl').write_text(json.dumps(line) + '\n', encoding='utf-8')
    return tmp_path / 'projects'


def test_claude_code_ingest_fills_the_split_and_completes_old_rows(tmp_path):
    home = tmp_path / 'h'
    proj = transcript(tmp_path, {})  # first run: a transcript without cache_creation detail
    claudecode.ingest(proj, home, now=time.time() + 9999)
    path = sdk.ledger_path(home, 'claude-code')
    assert rows(path, 'cache_write_5m_tokens, cache_write_1h_tokens') == [
        {'cache_write_5m_tokens': None, 'cache_write_1h_tokens': None}]
    proj = transcript(tmp_path, {'cache_creation': {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 10}})
    out = claudecode.ingest(proj, home, now=time.time() + 9999)
    assert out['written'] == 0 and out['upgraded'] == 1  # the stored row gained its split
    assert rows(path, 'cache_write_5m_tokens, cache_write_1h_tokens') == [
        {'cache_write_5m_tokens': 0, 'cache_write_1h_tokens': 10}]
    assert claudecode.ingest(proj, home, now=time.time() + 9999)['upgraded'] == 0  # idempotent


def test_claude_code_split_that_does_not_add_up_is_dropped_not_the_call(tmp_path):
    home = tmp_path / 'h'
    proj = transcript(tmp_path, {'cache_creation': {'ephemeral_5m_input_tokens': 3, 'ephemeral_1h_input_tokens': 3}})
    assert claudecode.ingest(proj, home, now=time.time() + 9999)['written'] == 1
    r, = rows(sdk.ledger_path(home, 'claude-code'))
    assert r['cache_write_tokens'] == 10 and r['cache_write_5m_tokens'] is None


def test_otlp_span_split_attributes_round_trip_through_export(tmp_path):
    home = tmp_path / 'h'
    sdk.record(event(cache_write_5m_tokens=50, cache_write_1h_tokens=150), home)
    got = export.load_rows(home, all_outcomes=True)
    text = export.render(got, 'csv')
    header = next(csv.reader(io.StringIO(text)))
    assert header[-2:] == ['cache_write_5m_tokens', 'cache_write_1h_tokens'] and header[:3] == ['profile', 'event_id', 'session_id']
    jl = json.loads(export.render(got, 'jsonl'))
    assert (jl['cache_write_5m_tokens'], jl['cache_write_1h_tokens']) == (50, 150)
    doc = json.loads(export.render(got, 'otlp-json'))
    keys = {a['key'] for a in doc['resourceSpans'][0]['scopeSpans'][0]['spans'][0]['attributes']}
    assert {'tokenscope.cache_write_5m_tokens', 'tokenscope.cache_write_1h_tokens'} <= keys
    from tokenscope import otel
    ev, _ = otel.map_span(doc['resourceSpans'][0]['scopeSpans'][0]['spans'][0], 'tester')
    assert (ev['cache_write_5m_tokens'], ev['cache_write_1h_tokens']) == (50, 150)


def test_weighted_ttl_split_is_opt_in():
    row = {'input_tokens': 1000, 'output_tokens': 0, 'cached_input_tokens': 0, 'cache_write_tokens': 100,
           'cache_write_5m_tokens': 0, 'cache_write_1h_tokens': 100}
    w = diagnose.DEFAULT_WEIGHTS
    assert diagnose.weighted(row, w)['cache_write'] == 125.0  # default: flat 1.25
    assert diagnose.weighted(row, w, ttl_split=True)['cache_write'] == 200.0
    assert diagnose.weighted({**row, 'cache_write_5m_tokens': None}, w, ttl_split=True)['cache_write'] == 125.0


# --- model at write time ---------------------------------------------------------------------------------------------

def test_model_falls_back_to_response_model_at_write_time(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    record(path, 'post_api_request', {'api_request_id': 'a', 'started_at': NOW, 'response_model': 'claude-x-1'})
    record(path, 'post_api_request', {'api_request_id': 'b', 'started_at': NOW + 1, 'model': 'asked', 'response_model': 'got'})
    record(path, 'post_api_request', {'api_request_id': 'c', 'started_at': NOW + 2})
    assert [r['model'] for r in rows(path)] == ['claude-x-1', 'asked', None]


# --- --db scoping ----------------------------------------------------------------------------------------------------

def test_models_db_reads_only_that_ledger(tmp_path, capsys, monkeypatch):
    home = tmp_path / 'hermes'
    other = home / 'profiles' / 'other'
    for d, model in ((home, 'model-default'), (other, 'model-other')):
        record(d / 'tokenscope' / 'ledger.sqlite3', 'post_api_request',
               {'api_request_id': 'a', 'started_at': NOW - 60, 'ended_at': NOW - 59, 'model': model,
                'usage': {'input_tokens': 5, 'cache_read_tokens': 0, 'cache_write_tokens': 0, 'output_tokens': 5,
                          'prompt_tokens': 5}})
    monkeypatch.setenv('TOKENSCOPE_HOME', str(home))
    assert main(['models', '--json']) == 0
    assert 'model-other' in capsys.readouterr().out  # --home alone: every ledger
    assert main(['--db', str(other / 'tokenscope' / 'ledger.sqlite3'), 'models', '--json']) == 0
    cap = capsys.readouterr()
    assert 'model-other' in cap.out and 'model-default' not in cap.out
    assert 'scopes `models`' in cap.err


def test_db_that_cannot_scope_a_report_fails_loudly(tmp_path, capsys):
    assert main(['--db', str(tmp_path / 'x.sqlite3'), 'models']) == 2
    assert '--db is not supported here' in capsys.readouterr().err


# --- error text, doctor ----------------------------------------------------------------------------------------------

def test_error_text_hides_paths_and_is_bounded():
    err = sqlite3.OperationalError('unable to open C:\\Users\\alice\\ledger.sqlite3 and /home/bob/x.db ' + 'z' * 500)
    text = core.error_text(err)
    assert text.startswith('OperationalError: unable to open <path> and <path>')
    assert 'alice' not in text and 'bob' not in text and len(text) <= core.ERROR_TEXT_MAX


def test_last_error_is_shown_by_status_and_doctor(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, '_shim_problem', lambda: None)
    path = tmp_path / 'ledger.sqlite3'
    record(path, 'post_api_request', {'api_request_id': 'a', 'started_at': NOW})
    with closing(core.connect_writer(path)) as db, core.writer_transaction(db):
        core.set_meta(db, {'last_write_error': core.error_text(OSError('disk I/O error'))})
    assert main(['--db', str(path), 'status']) == 0
    assert json.loads(capsys.readouterr().out)['last_errors'] == {'last_write_error': 'OSError: disk I/O error'}
    assert main(['--db', str(path), 'doctor']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['schema_version'] == 4 and out['last_errors']['last_write_error'].startswith('OSError')


def test_observer_stores_the_failure_text_with_the_next_write(tmp_path):
    from tokenscope.observer import Observer
    path = tmp_path / 'ledger.sqlite3'
    obs = Observer(path)
    obs._errors['last_maintenance_error'] = core.error_text(sqlite3.OperationalError('boom'))
    obs.callback('post_api_request')(api_request_id='a', started_at=NOW)
    assert obs.close(timeout=10)
    with closing(sqlite3.connect(path)) as db:
        assert dict(db.execute('SELECT * FROM ledger_meta')) == {'last_maintenance_error': 'OperationalError: boom'}


# --- orphaned shim ---------------------------------------------------------------------------------------------------

def test_doctor_reports_a_shim_that_cannot_start_and_changes_nothing(tmp_path, capsys, monkeypatch):
    shim = tmp_path / 'tokenscope.exe'
    shim.write_bytes(b'x')
    monkeypatch.setattr(cli, '_on_path', lambda name: str(shim))
    monkeypatch.setattr(cli, '_run_probe', lambda cmd, timeout: (
        2, f'error: Failed to canonicalize script path {tmp_path}\\venv\\Scripts\\tokenscope.exe'))
    path = tmp_path / 'ledger.sqlite3'
    record(path, 'post_api_request', {'api_request_id': 'a', 'started_at': NOW})
    assert main(['--db', str(path), 'doctor']) == 0  # a warning, not a ledger failure
    out = json.loads(capsys.readouterr().out)
    assert out['shim']['path'] == str(shim) and 'Failed to canonicalize' in out['shim']['problem']
    for private in (str(tmp_path), tmp_path.name, tmp_path.parent.name, Path.home().name):  # path and user name
        assert private not in out['shim']['problem']
    assert 'uv tool install --force' in out['shim']['fix'] and any('does not start' in w for w in out['warnings'])
    assert shim.exists()
    monkeypatch.setattr(cli, '_run_probe', lambda cmd, timeout: (0, 'tokenscope 1'))
    assert cli._shim_problem() is None
    monkeypatch.setattr(cli, '_on_path', lambda name: None)
    assert cli._shim_problem() is None


# --- study mode ------------------------------------------------------------------------------------------------------

def expired_ledger(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.sqlite3'
    monkeypatch.setenv('TOKENSCOPE_RETENTION_SECONDS', '1')
    record(path, 'post_api_request', {'api_request_id': 'a', 'started_at': NOW})
    later = time.time() + 100  # from the real clock: receipts are stamped with it, not with this module's import time
    monkeypatch.setattr(time, 'time', lambda: later)  # the receipt has expired
    return path


def test_default_retention_prunes_expired_rows(tmp_path, monkeypatch):
    path = expired_ledger(tmp_path, monkeypatch)
    with closing(core.connect_writer(path)) as db:
        core.maintain(db, path.resolve(), 64 * 1024**2)
    assert rows(path) == []


def test_study_mode_keeps_expired_rows_and_doctor_warns(tmp_path, monkeypatch, capsys):
    path = expired_ledger(tmp_path, monkeypatch)
    monkeypatch.setenv('TOKENSCOPE_STUDY', '1')
    monkeypatch.setattr(cli, '_shim_problem', lambda: None)
    with closing(core.connect_writer(path)) as db:
        core.maintain(db, path.resolve(), 64 * 1024**2)
    assert len(rows(path)) == 1
    assert main(['--db', str(path), 'doctor']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['study_mode'] is True and 'pruning is OFF' in out['warnings'][0] and 'ceiling' in out['warnings'][0]
    monkeypatch.setenv('TOKENSCOPE_MAX_BYTES', str(256 * 1024))  # the hard size ceiling still applies
    monkeypatch.setattr(core, 'ledger_bytes', lambda p: 250 * 1024)
    assert main(['--db', str(path), 'doctor']) == 0
    assert any('above 90%' in w for w in json.loads(capsys.readouterr().out)['warnings'])


def test_study_mode_off_by_default(monkeypatch):
    monkeypatch.delenv('TOKENSCOPE_STUDY', raising=False)
    assert core.study_mode() is False
    monkeypatch.setenv('TOKENSCOPE_STUDY', 'yes')
    assert core.study_mode() is False


# --- price sheet -----------------------------------------------------------------------------------------------------

def test_price_sheet_values_and_unknowns():
    # Expected USD worked out by hand from the pricing page (read 2026-12-18), per 1M tokens, never from the sheet:
    # 0.5M uncached, 2M cache read, 0.1M 5m write, 0.2M 1h write, 0.3M output.
    kw = dict(uncached=500_000, cache_read=2_000_000, cache_write_5m=100_000, cache_write_1h=200_000, output=300_000)
    # sonnet 2 / 0.10 / 2.5 / 4 / 10: 1.0 + 0.2 + 0.25 + 0.8 + 3.0
    assert prices.price('claude-sonnet-5-5', **kw) == pytest.approx(5.25)
    # opus 4 / 0.20 / 5 / 8 / 20: 2.0 + 0.4 + 0.5 + 1.6 + 6.0
    assert prices.price('anthropic/claude-opus-5.5-20261201', **kw) == pytest.approx(10.5)
    # mythos = fable 5.2: 8 / 0.20 / 10 / 16 / 40: 4.0 + 0.4 + 1.0 + 3.2 + 12.0
    assert prices.price('claude-mythos-5-2', **kw) == pytest.approx(20.6)
    assert prices.price('claude-fable-5-2', **kw) == pytest.approx(20.6)
    # haiku, prompt <= 100k: 0.10 / 0.01 / 0.125 / 0.20 / 0.50
    small = dict(uncached=50_000, cache_read=20_000, cache_write_5m=10_000, cache_write_1h=10_000, output=40_000)
    assert prices.price('claude-haiku-5-5', **small) == pytest.approx(0.005 + 0.0002 + 0.00125 + 0.002 + 0.02)
    # haiku, prompt > 100k (400k here): 0.50 / 0.05 / 0.625 / 1.00 / 2.50: 0.05 + 0.01 + 0.0625 + 0.1 + 0.25
    big = dict(uncached=100_000, cache_read=200_000, cache_write_5m=100_000, cache_write_1h=100_000, output=100_000)
    assert prices.price('claude-haiku-5-5', **big) == pytest.approx(0.4725)
    edge = dict(small, cache_read=0, cache_write_5m=0, cache_write_1h=0, output=1_000_000)
    assert prices.price('claude-haiku-5-5', **{**edge, 'uncached': 100_000}) == pytest.approx(0.01 + 0.50)  # tier 1
    assert prices.price('claude-haiku-5-5', **{**edge, 'uncached': 100_001}) == pytest.approx(0.0500005 + 2.50)  # tier 2
    # unknowns stay None, never 0
    assert prices.price('some-other-model', **kw) is None and prices.price(None, **kw) is None
    assert prices.price('claude-sonnet-5-5', **{**kw, 'output': None}) is None
    # the date behind a number is available with it
    assert prices.quote('claude-sonnet-5-5', **kw) == (pytest.approx(5.25), '2026-12-18')
    assert prices.quote('claude-haiku-5-5', **big)[1] == '2026-12-18' and prices.quote('nope', **kw) is None
    for entry in prices.SHEET.values():
        assert entry.as_of and entry.source.startswith('https://')


def test_reprice_row_needs_a_known_split():
    row = {'model': 'claude-sonnet-5-5', 'input_tokens': 1_000_000, 'output_tokens': 0, 'cached_input_tokens': 0,
           'cache_write_tokens': 1_000_000, 'cache_write_5m_tokens': None, 'cache_write_1h_tokens': None}
    assert prices.reprice_row(row) is None  # the write's TTL is unknown
    assert prices.reprice_row({**row, 'cache_write_5m_tokens': 0, 'cache_write_1h_tokens': 1_000_000}) == pytest.approx(4)
    assert prices.reprice_row({**row, 'cache_write_tokens': 0, 'input_tokens': 1_000_000}) == pytest.approx(2)
    assert prices.reprice_row({**row, 'output_tokens': None}) is None
    # a haiku row above 100k prompt tokens is priced at the long-prompt tier, by hand: 0.2M uncached at 0.50, 0.8M read at
    # 0.05 and 1M output at 2.50 (tier 1 would give 0.02 + 0.008 + 0.50)
    haiku = {**row, 'model': 'claude-haiku-5-5', 'input_tokens': 1_000_000, 'output_tokens': 1_000_000,
             'cached_input_tokens': 800_000, 'cache_write_tokens': 0}
    assert prices.reprice_row(haiku) == pytest.approx(0.1 + 0.04 + 2.5)
    assert prices.quote_row(haiku) == (pytest.approx(2.64), '2026-12-18')
    assert prices.quote_row({**haiku, 'model': None}) is None
