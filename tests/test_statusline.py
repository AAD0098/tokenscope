"""`tokenscope statusline`: tolerant of any stdin, never non-zero, no money, cached ledger signal."""
import json
import subprocess
import sys
import time

import pytest

from tokenscope import sdk, statusline
from tokenscope.cli import main

FULL = {'model': {'display_name': 'Opus'}, 'context_window': {'used_percentage': 8.4}, 'prompt_cache': {'hit_ratio': 0.91},
        'cost': {'total_cost_usd': 0.01234}}


@pytest.fixture
def home(tmp_path):
    now = time.time()
    sdk.record(dict(agent='codex', event_id='a', outcome='success', started_at=now - 60, input_tokens=1000, output_tokens=500), tmp_path)
    sdk.record(dict(agent='codex', event_id='b', outcome='success', started_at=now - 30), tmp_path)  # unknown usage
    return tmp_path


def run(stdin, home, *flags):
    return subprocess.run([sys.executable, '-m', 'tokenscope.cli', 'statusline', '--home', str(home), *flags],
                          input=stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode(), capture_output=True, timeout=60)


def test_full_input(home):
    p = run(FULL, home, '--ascii')
    assert p.returncode == 0
    assert p.stdout.decode() == 'ctx 8% | cache 91% | Opus | 24h 1.5k tok+?\n'
    assert b'$' not in p.stdout and b'0.01' not in p.stdout


def test_partial_and_garbage_never_fail(home):
    assert run({'model': {'display_name': 'Opus'}}, home, '--ascii').stdout.decode().startswith('Opus | 24h')
    assert run({'context_window': {'used_percentage': None}, 'prompt_cache': {'hit_ratio': 'x'}}, home, '--ascii').stdout.decode() == '24h 1.5k tok+?\n'
    for junk in (b'', b'not json', b'[1,2]', b'null', b'\xff\xfe', b'{"model": 5}', b'[' * 100000, b'x' * 600_000):
        p = run(junk, home)
        assert p.returncode == 0 and p.stdout.endswith(b'\n') and p.stdout.count(b'\n') == 1 and b'$' not in p.stdout


def test_unreadable_home_prints_minimal_line(tmp_path):
    p = run({}, tmp_path / 'missing', '--ascii')
    assert p.returncode == 0 and p.stdout == b'tokenscope\n'


def test_print_config_edits_nothing(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(['statusline', '--print-config']) == 0
    assert json.loads(capsys.readouterr().out) == {'statusLine': {'type': 'command', 'command': 'tokenscope statusline', 'padding': 0}}
    assert list(tmp_path.iterdir()) == []


def test_signal_is_cached_for_a_minute(home):
    now = time.time()
    assert statusline.tokens_24h(home, now) == (1500, 1, False)
    cache = home / 'tokenscope' / statusline.CACHE
    assert json.loads(cache.read_text())['tokens'] == 1500
    sdk.record(dict(agent='codex', event_id='c', outcome='success', started_at=now, input_tokens=100, output_tokens=0), home)
    assert statusline.tokens_24h(home, now + 30) == (1500, 1, False)  # served from the cache
    assert statusline.tokens_24h(home, now + 61) == (1600, 1, False)  # refreshed after TTL


def test_stale_value_served_when_refresh_fails_and_expires_after_a_day(home, monkeypatch):
    now = time.time()
    assert statusline.tokens_24h(home, now) == (1500, 1, False)
    monkeypatch.setattr(statusline, '_sum_24h', lambda *a: (_ for _ in ()).throw(TimeoutError()))
    assert statusline.tokens_24h(home, now + 100) == (1500, 1, True)
    assert statusline.render({}, home, True, now + 100) == '24h 1.5k tok+?~'
    assert statusline.tokens_24h(home, now + 86401) is None


def test_empty_window_renders_the_same_cold_and_cached(tmp_path):
    now = time.time()
    sdk.record(dict(agent='codex', event_id='old', outcome='success', started_at=now - 3 * 86400, input_tokens=5, output_tokens=5), tmp_path)
    assert statusline.tokens_24h(tmp_path, now) is None
    assert statusline.tokens_24h(tmp_path, now + 5) is None  # cached: still no '24h 0 tok'
    assert not list((tmp_path / 'tokenscope').glob(f'{statusline.CACHE}.*'))


def test_unknown_flag_still_exits_zero(home):
    p = run({}, home, '--nonsense')
    assert p.returncode == 0 and p.stdout == b'tokenscope\n'


def test_statusline_only_adds_its_cache_file(home):
    def files():
        # SQLite recreates the empty -wal/-shm sidecars of a WAL ledger even for a mode=ro reader; no other file may appear
        return {p.relative_to(home) for p in home.rglob('*') if p.is_file() and not p.name.endswith(('-wal', '-shm'))}
    before = files()
    assert run(FULL, home, '--ascii').returncode == 0
    assert files() - before == {(home / 'tokenscope' / statusline.CACHE).relative_to(home)}


def test_no_ledger_no_cache_file(tmp_path):
    assert statusline.tokens_24h(tmp_path) is None
    assert not (tmp_path / 'tokenscope').exists()


def test_human():
    assert [statusline.human(n) for n in (0, 999, 1500, 2_000_000, 3_100_000_000)] == ['0', '999', '1.5k', '2M', '3.1B']


def test_failed_refresh_backs_off_for_a_ttl(home, monkeypatch):
    now = time.time()
    statusline.tokens_24h(home, now)
    calls = []
    monkeypatch.setattr(statusline, '_sum_24h', lambda *a: calls.append(1) or (_ for _ in ()).throw(TimeoutError()))
    assert statusline.tokens_24h(home, now + 100) == (1500, 1, True)
    assert statusline.tokens_24h(home, now + 130) == (1500, 1, True)  # no second attempt inside the back-off
    assert len(calls) == 1
    statusline.tokens_24h(home, now + 170)
    assert len(calls) == 2


def test_failed_first_refresh_backs_off_without_a_cache(home, monkeypatch):
    now = time.time()
    calls = []
    monkeypatch.setattr(statusline, '_sum_24h', lambda *a: calls.append(1) or (_ for _ in ()).throw(TimeoutError()))
    assert statusline.tokens_24h(home, now) is None
    assert statusline.tokens_24h(home, now + 30) is None  # backed off: no second 1 s attempt
    assert len(calls) == 1
    statusline.tokens_24h(home, now + statusline.TTL + 1)
    assert len(calls) == 2


def test_unreadable_ledger_marks_the_sum_stale(home):
    bad = home / 'tokenscope' / 'agents' / 'claude-code' / 'tokenscope'
    bad.mkdir(parents=True)
    (bad / 'ledger.sqlite3').write_bytes(b'not a database' * 100)
    assert statusline.tokens_24h(home, time.time()) == (1500, 1, True)
