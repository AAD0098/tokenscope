"""Dashboard route cache: bounded, single-flight, profile-isolated, failures never cached (dashboard/plugin_api.py)."""
from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types

import pytest

from test_dashboard_support import DASHBOARD
from test_v2 import make_home


@pytest.fixture
def api(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    hc = types.ModuleType("hermes_constants")
    holder = {"home": home}
    hc.get_hermes_home = lambda: holder["home"]
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    spec = importlib.util.spec_from_file_location("ts_plugin_api_cache", DASHBOARD / "plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.home = home
    mod.switch = lambda name: holder.update(home=home if name == "default" else home / "profiles" / name)
    monkeypatch.setenv(mod.COMBINED_ENV, "*")  # these tests also exercise authorized profiles and the combined set
    yield mod
    mod.cache_clear()


def test_route_cache_and_flights_stay_bounded_across_arbitrary_ranges(api):
    for days in range(1, 91):
        for prof in ("default", "combined", "coder"):  # three distinct profile sets x 90 ranges = 270 keys > the 256 cap
            api.switch("coder" if prof == "coder" else "default")
            assert (api.get_trend(scope="combined", days=days) if prof == "combined" else api.get_trend(days=days))["status"] == "ok"
    s = api.cache_stats()
    assert s["routes"]["entries"] <= api.ROUTE_CACHE_MAX and s["routes"]["in_flight"] == 0
    assert s["routes"]["evictions"] > 0
    assert s["scans"]["entries"] <= s["scans"]["max_entries"] and s["scans"]["in_flight"] == 0


def test_unknown_profiles_never_reach_the_cache(api):
    for i in range(300):
        assert api.get_overview(profile=f"nope{i}")["status"] == "error"
    assert api.cache_stats()["routes"]["entries"] == 0


def test_concurrent_identical_requests_compute_once(api, monkeypatch):
    from tokenscope import dashboard_data
    real, n, gate = dashboard_data.tools, [0], threading.Event()

    def slow(*a, **k):
        n[0] += 1
        gate.wait(5)
        return real(*a, **k)
    monkeypatch.setattr(dashboard_data, "tools", slow)
    out = []
    ts = [threading.Thread(target=lambda: out.append(api.get_tools())) for _ in range(8)]
    for t in ts:
        t.start()
    time.sleep(0.1)
    gate.set()
    for t in ts:
        t.join(10)
    assert n[0] == 1 and len(out) == 8 and all(o["status"] == "ok" for o in out)
    assert all(o == out[0] for o in out)


def test_profile_and_range_are_isolated(api):
    a = api.get_overview(scope="combined")
    api.switch("coder")
    c = api.get_overview(profile="coder")
    assert a["scope"]["mode"] == "combined" and c["scope"] == {"mode": "profile", "profile": "coder", "combined_available": True}
    assert a["week"]["calls"] != c["week"]["calls"]
    assert api.get_overview(scope="combined")["scope"]["mode"] == "combined"  # cached combined payload, not the coder one
    assert api.get_overview()["scope"]["profile"] == "coder"  # the default is the active profile, not the combined payload
    api.switch("default")
    assert api.get_overview()["scope"]["profile"] == "default"
    assert api.get_tools(days=1)["days"] == 1 and api.get_tools(days=7)["days"] == 7


def test_failed_computation_is_not_cached(api, monkeypatch):
    from tokenscope import dashboard_data
    real, n = dashboard_data.waste, [0]

    def flaky(*a, **k):
        n[0] += 1
        if n[0] == 1:
            raise OSError("disk went away")
        return real(*a, **k)
    monkeypatch.setattr(dashboard_data, "waste", flaky)
    r = api.get_waste()
    assert r == {"status": "error", "issues": ["waste raised OSError"]}  # class name only, no message or path
    assert api.get_waste()["status"] == "ok" and n[0] == 2
    assert api.cache_stats()["routes"]["in_flight"] == 0


def test_context_is_never_cached(api):
    api.get_context()
    api.get_context()
    assert api.cache_stats()["routes"]["entries"] == 0


def test_cachebust_shares_the_bounded_route_cache(api, monkeypatch):
    import tokenscope.cachebust as cb
    n = [0]
    monkeypatch.setattr(cb, "report", lambda db: n.__setitem__(0, n[0] + 1) or {"busts": 0})
    db = api.home / "tokenscope" / "ledger.sqlite3"
    assert db.is_file()
    a, b = api.get_cachebust(), api.get_cachebust()
    assert a == b and a["status"] == "ok" and n[0] == 1
    assert api.cache_stats()["routes"]["entries"] == 1


def test_stats_hold_no_names_paths_or_payloads(api):
    api.switch("coder")
    api.get_overview(profile="coder")
    s = repr(api.cache_stats())
    assert "coder" not in s and str(api.home) not in s and "calls" not in s


def test_scans_survive_staggered_requests_and_are_released_after_the_grace(api, monkeypatch):
    """A browser staggers the page's requests: the shared scans must outlive a brief idle gap, then go."""
    monkeypatch.setattr(api, "SCAN_IDLE_GRACE", 0.3)
    api.get_tools(days=7)
    scans = sys.modules["tokenscope.sources"].scan_cache_stats
    held = scans()["entries"]
    assert held > 0 and api._idle_timer is not None
    api.get_waste(days=7)  # arrives inside the grace: reuses the scans (no new miss for the shared tool-result scan)
    assert scans()["hits"] + scans()["coalesced"] > 0
    deadline = time.monotonic() + 5
    while scans()["entries"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert scans()["entries"] == 0 and api._idle_timer is None and api.cache_stats()["active_routes"] == 0


# ---- stale-while-revalidate ------------------------------------------------------------------------------------------

def _age_route_cache(api, seconds):
    """Make every stored route payload `seconds` older (the cache's clock is monotonic; shift the stored stamps)."""
    rc = api._routes()
    with rc._guard:
        for k, (t, v, w) in list(rc._data.items()):
            rc._data[k] = (t - seconds, v, w)


def _drain(api):
    if api._refresher is not None:
        api._refresher.submit(lambda: None).result(5)  # one worker: this runs after every queued refresh


def test_revisit_after_ttl_is_served_stale_at_once_and_refreshed_in_the_background(api, monkeypatch):
    from tokenscope import dashboard_data
    real, n = dashboard_data.tools, [0]

    def counted(*a, **k):
        n[0] += 1
        return real(*a, **k)
    monkeypatch.setattr(dashboard_data, "tools", counted)
    first = api.get_tools()
    assert first["status"] == "ok" and "data_age_s" not in first and n[0] == 1
    _age_route_cache(api, api.CACHE_TTL + 60)
    stale = api.get_tools()
    assert stale["data_age_s"] >= api.CACHE_TTL + 60  # labelled with its age
    assert {k: v for k, v in stale.items() if k != "data_age_s"} == first
    _drain(api)
    assert n[0] == 2  # exactly one background recomputation
    again = api.get_tools()
    assert "data_age_s" not in again and n[0] == 2
    s = api.cache_stats()["routes"]
    assert (s["stale_served"], s["refreshes"], s["in_flight"]) == (1, 1, 0)


def test_refresh_param_never_returns_a_stale_payload(api, monkeypatch):
    api.get_overview()
    _age_route_cache(api, api.CACHE_TTL + 5)
    out = api.get_overview(refresh=True)
    assert out["status"] == "ok" and "data_age_s" not in out


def test_payload_older_than_ttl_plus_stale_is_recomputed_before_it_is_shown(api):
    api.get_waste()
    _age_route_cache(api, api.CACHE_TTL + api.CACHE_STALE + 1)
    out = api.get_waste()
    assert "data_age_s" not in out and api.cache_stats()["routes"]["stale_served"] == 0


def test_failed_background_refresh_keeps_serving_the_stale_payload(api, monkeypatch):
    from tokenscope import dashboard_data
    first = api.get_models()
    _age_route_cache(api, api.CACHE_TTL + 10)

    def boom(*a, **k):
        raise OSError("database is locked")
    monkeypatch.setattr(dashboard_data, "models", boom)
    assert api.get_models()["status"] == "ok"
    _drain(api)
    out = api.get_models()
    assert out["status"] == "ok" and "data_age_s" in out
    assert {k: v for k, v in out.items() if k != "data_age_s"} == first
    assert api.cache_stats()["routes"]["failures"] >= 1


def test_stale_payloads_stay_profile_isolated(api):
    api.switch("default")
    mine = api.get_overview()
    api.switch("coder")
    theirs = api.get_overview()
    _age_route_cache(api, api.CACHE_TTL + 10)
    assert api.get_overview()["scope"] == theirs["scope"]
    api.switch("default")
    assert api.get_overview()["scope"] == mine["scope"]
    _drain(api)
