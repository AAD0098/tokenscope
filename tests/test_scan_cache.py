"""Dashboard performance: the shared scan cache and the light overview (behaviour, not timings)."""
import threading
import time

import pytest

from test_v2 import NOW, make_home
from tokenscope import dashboard_data, sources, summary


@pytest.fixture
def home(tmp_path):
    return make_home(tmp_path)


def _count_calls(monkeypatch, name):
    n = []
    real = getattr(sources, name)

    def counted(*a, **k):
        n.append(1)
        return real(*a, **k)

    monkeypatch.setattr(sources, name, counted)
    return n


def test_cache_is_off_by_default(home, monkeypatch):
    n = _count_calls(monkeypatch, '_load_tool_results')
    sources.load_tool_results(home, None, NOW - 86400)
    sources.load_tool_results(home, None, NOW - 86400)
    assert len(n) == 2 and sources.SCAN_TTL == 0


def test_identical_scans_are_shared_and_callers_get_copies(home, monkeypatch):
    monkeypatch.setattr(sources, 'SCAN_TTL', 30)
    n = _count_calls(monkeypatch, '_load_tool_results')
    base = (NOW - 86400) - (NOW - 86400) % 60  # minute-aligned: NOW is wall-clock, so +0.75 could cross a minute
    a = sources.load_tool_results(home, None, base + 0.25)
    b = sources.load_tool_results(home, None, base + 0.75)  # same minute: one scan serves both
    assert len(n) == 1 and a == b and a
    a[0]['tool'] = 'mutated'
    assert sources.load_tool_results(home, None, base + 0.5)[0]['tool'] != 'mutated'


def test_each_caller_gets_exactly_its_own_window(home, monkeypatch):
    monkeypatch.setattr(sources, 'SCAN_TTL', 30)
    wide = sources.load_requests(home, None, NOW - 3600)
    narrow = sources.load_requests(home, None, NOW - 600 + 15)  # rows started at NOW-600+10 and later only
    assert len(wide) == 4 and [r['started_at'] for r in narrow] == [r['started_at'] for r in wide if r['started_at'] >= NOW - 585]
    assert len(narrow) < len(wide)
    assert wide == sources._load_requests(home, None, NOW - 3600)


def test_concurrent_identical_scans_run_once(home, monkeypatch):
    monkeypatch.setattr(sources, 'SCAN_TTL', 30)
    real = sources._load_tool_results
    n = []

    def slow(*a, **k):
        n.append(1)
        time.sleep(0.2)
        return real(*a, **k)

    monkeypatch.setattr(sources, '_load_tool_results', slow)
    out = []
    ts = [threading.Thread(target=lambda: out.append(sources.load_tool_results(home, None, NOW - 86400))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(n) == 1 and len(out) == 6 and all(o == out[0] for o in out)


def test_ttl_expiry_rescans(home, monkeypatch):
    monkeypatch.setattr(sources, 'SCAN_TTL', 0.05)
    n = _count_calls(monkeypatch, '_load_requests')
    sources.load_requests(home, None, NOW - 3600)
    time.sleep(0.1)
    sources.load_requests(home, None, NOW - 3600)
    assert len(n) == 2


def test_overview_is_light_and_unchanged(home, monkeypatch):
    n = _count_calls(monkeypatch, '_load_tool_results')
    monkeypatch.setattr(sources, 'SCAN_TTL', 30)
    light = dashboard_data.overview(home, None, 7, NOW)
    assert not n, 'overview must not scan tool results'
    full = {k: summary.build(home, None, d, NOW)[k] for d in (1,) for k in ('calls', 'weighted', 'by_model')}
    assert light['today']['calls'] == full['calls'] and light['today']['weighted'] == full['weighted']
