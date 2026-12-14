"""Backend contract: status taxonomy, read-only behaviour, input hygiene."""
from __future__ import annotations

import importlib.util
import sys
import types

import pytest

from test_dashboard_support import DASHBOARD, FIXTURE_EDGE, core, make_ledger, snapshot


@pytest.fixture
def api(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    spec = importlib.util.spec_from_file_location("ts_plugin_api", DASHBOARD / "plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.home = home
    return mod


def fake_summary(monkeypatch, result):
    fake = types.ModuleType("tokenscope.core")
    fake.summary = result if callable(result) else (lambda _db: result)
    monkeypatch.setitem(sys.modules, "tokenscope.core", fake)


FC = {"input_tokens": 4, "output_tokens": 4, "cached_input_tokens": 4, "cache_write_tokens": 0, "reasoning_tokens": 0}
GOOD = {"requests": 4, "input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 30, "tasks": [], "field_coverage": FC}


def test_missing_ledger_creates_nothing(api):
    r = api.get_summary()
    assert r["status"] == "missing" and r["summary"] is None
    assert not (api.home / "tokenscope").exists()


def test_ok_matches_real_core_and_get_is_read_only(api):
    db = make_ledger(api.home)
    before = snapshot(api.home)  # taken before any read
    want = core.summary(db)
    r = api.get_summary()
    assert r["status"] == "ok" and r["issues"] == []
    s = r["summary"]
    for k in ("requests", "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens", "reasoning_tokens"):
        assert s[k] == want[k] and isinstance(s[k], int)
    assert s["cached_input_tokens"] + s["cache_write_tokens"] <= s["input_tokens"]
    assert {t.get("task_id") for t in s["tasks"]} >= {"billing-refactor", "flaky-test-triage"}
    assert {t["attribution"] for t in s["tasks"]} == {"explicit", "inferred", "unallocated"}
    cov = s["coverage"]
    assert cov["account_complete"] is False and cov["with_usage"] == s["requests"] - cov["without_usage"] == 16
    assert cov["without_usage"] == 2
    assert "account" not in s  # null plan/quota/cost never forwarded
    assert r["ledger"] == "tokenscope/ledger.sqlite3"
    # The ledger itself is untouched. core.reader opens WAL databases mode=ro, which makes SQLite
    # create the -shm/-wal sidecars on first read (shown by the direct core.summary call above too);
    # nothing else may appear and the main file must not change.
    after = snapshot(api.home)
    assert after[0] == before[0] and {n for n, *_ in after} <= {"ledger.sqlite3", "ledger.sqlite3-shm", "ledger.sqlite3-wal"}
    assert db.stat().st_size == before[0][1]


def test_empty_real_ledger(api):
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "empty" and r["summary"]["requests"] == 0


def test_partial_missing_counter_is_null_not_zero(api, monkeypatch):
    fake_summary(monkeypatch, {k: v for k, v in GOOD.items() if k != "cached_input_tokens"})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "partial"
    assert r["summary"]["cached_input_tokens"] is None and r["summary"]["requests"] == 4
    assert any("cached_input_tokens is missing" in i for i in r["issues"])


@pytest.mark.parametrize("bad", ["n/a", None, {"a": 1}])
def test_partial_tasks_not_list(api, monkeypatch, bad):
    fake_summary(monkeypatch, {**GOOD, "tasks": bad})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "partial" and r["summary"]["tasks"] is None


@pytest.mark.parametrize("v", [-1, 1.5, "7", True])
def test_invalid_counter_is_partial(api, monkeypatch, v):
    fake_summary(monkeypatch, {**GOOD, "requests": v})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "partial" and r["summary"]["requests"] is None


def test_non_object_summary_is_error(api, monkeypatch):
    fake_summary(monkeypatch, [1, 2])
    make_ledger(api.home, fixture=[])
    assert api.get_summary()["status"] == "error"


def test_cached_exceeding_input_is_withheld(api, monkeypatch):
    fake_summary(monkeypatch, {**GOOD, "cached_input_tokens": 90, "cache_write_tokens": 20,
                                      "field_coverage": {**FC, "cache_write_tokens": 4}})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "partial" and r["summary"]["cached_input_tokens"] is None
    assert r["summary"]["cache_write_tokens"] is None


def test_hostile_task_content_is_flattened(api, monkeypatch):
    fake_summary(monkeypatch, {**GOOD, "tasks": [
        {"task_id": "<img src=x onerror=alert(1)>" + "x" * 500, "input_tokens": 5, "nested": {"a": 1}, "f": float("nan")}, "junk"]})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    t = r["summary"]["tasks"][0]
    assert r["status"] == "partial" and set(t) == {"task_id", "input_tokens"}  # nested/NaN dropped, "junk" skipped
    assert len(t["task_id"]) == api.MAX_TEXT  # stays data; React escapes it


def test_error_hides_exception_message(api, monkeypatch):
    def boom(_db):
        raise RuntimeError("boom at C:/secret/path")
    fake_summary(monkeypatch, boom)
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "error" and "secret" not in str(r) and "RuntimeError" in str(r["issues"])


def test_unavailable_when_core_not_importable(api, monkeypatch):
    make_ledger(api.home, fixture=[])
    monkeypatch.setitem(sys.modules, "tokenscope.core", None)  # import raises ImportError
    assert api.get_summary()["status"] == "unavailable"


def test_task_list_is_capped(api, monkeypatch):
    fake_summary(monkeypatch, {**GOOD, "tasks": [{"task_id": f"t{i}"} for i in range(api.MAX_TASKS + 25)]})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert len(r["summary"]["tasks"]) == api.MAX_TASKS and r["summary"]["tasks_total"] == api.MAX_TASKS + 25
    assert r["status"] == "partial"


def test_symlinked_ledger_is_refused(api, tmp_path):
    real = make_ledger(tmp_path / "elsewhere")
    d = api.home / "tokenscope"
    d.mkdir()
    try:
        (d / "ledger.sqlite3").symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert api.get_summary()["status"] == "missing"


def test_route_takes_no_parameters(api):
    assert {(r.path, tuple(r.methods)) for r in api.router.routes} == {
        (p, ("GET",)) for p in ("/summary", "/overview", "/tools", "/waste", "/context", "/windows", "/recommendations", "/optimise", "/cachebust", "/models", "/sessions", "/trend", "/anomalies", "/diagnostics")}
    assert api.get_summary.__code__.co_argcount == 0


def test_zero_unknown_and_partial_stay_distinct(api):
    make_ledger(api.home, fixture=FIXTURE_EDGE)
    r = api.get_summary()
    assert r["status"] == "ok", r["issues"]
    s = r["summary"]
    by = {t["task_id"]: t for t in s["tasks"]}
    zero, unk, part = by["all-zero"], by["never-reported"], by["with-failed-attempt"]
    assert zero["input_tokens"] == 0 and zero["field_coverage"]["input_tokens"] == zero["requests"] == 2   # complete zero
    assert "input_tokens" not in unk and unk["field_coverage"]["input_tokens"] == 0 and unk["requests"] == 2  # unknown
    assert part["input_tokens"] == 3_000 + 1_500 and part["requests"] == 4 and part["field_coverage"]["input_tokens"] == 3  # partial
    assert s["field_coverage"]["input_tokens"] == 5 and s["requests"] == 8 and s["input_tokens"] == 3_000 + 1_500 + 0


def test_empty_ledger_tokens_are_null_with_zero_coverage(api):
    make_ledger(api.home, fixture=[])
    s = api.get_summary()["summary"]
    assert s["input_tokens"] is None and s["field_coverage"]["input_tokens"] == 0 and s["requests"] == 0


def test_missing_field_coverage_is_partial(api, monkeypatch):
    fake_summary(monkeypatch, {k: v for k, v in GOOD.items() if k != "field_coverage"})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["status"] == "partial" and r["summary"]["field_coverage"] is None
    assert any("field_coverage is missing" in i for i in r["issues"])


def test_field_coverage_is_whitelisted_and_validated(api, monkeypatch):
    hostile = {**FC, "evil": 9, "input_tokens": 9, "output_tokens": True, "cached_input_tokens": -1, "reasoning_tokens": 2}
    fake_summary(monkeypatch, {**GOOD, "field_coverage": hostile, "reasoning_tokens": None})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    fc = r["summary"]["field_coverage"]
    assert set(fc) == set(api.TOKEN_FIELDS)
    assert fc["input_tokens"] is None and fc["output_tokens"] is None and fc["cached_input_tokens"] is None  # >requests, bool, negative
    assert fc["reasoning_tokens"] is None  # claims 2 reporters but the sum is null
    assert r["status"] == "partial" and r["summary"]["input_tokens"] is None  # sum no longer trusted


def test_coverage_zero_with_a_sum_is_withheld(api, monkeypatch):
    fake_summary(monkeypatch, {**GOOD, "field_coverage": {**FC, "output_tokens": 0}})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    assert r["summary"]["output_tokens"] is None and r["status"] == "partial"


def test_task_field_coverage_validated_and_capped(api, monkeypatch):
    tasks = [{"task_id": "a", "requests": 2, "input_tokens": 5, "field_coverage": {"input_tokens": 2, "x": 1, "output_tokens": 9}},
             {"task_id": "b", "requests": 2, "input_tokens": 5, "field_coverage": "junk"},
             {"task_id": "c", "requests": 2, "input_tokens": 5, "field_coverage": {"input_tokens": 0}}] + \
            [{"task_id": f"t{i}", "requests": 1} for i in range(api.MAX_TASKS + 5)]
    fake_summary(monkeypatch, {**GOOD, "tasks": tasks})
    make_ledger(api.home, fixture=[])
    r = api.get_summary()
    a, b, c = r["summary"]["tasks"][:3]
    assert set(a["field_coverage"]) == set(api.TOKEN_FIELDS) and a["field_coverage"]["output_tokens"] is None
    assert "field_coverage" not in b and "input_tokens" in b  # unusable coverage: the page shows it as unverified
    assert "input_tokens" not in c  # coverage 0 but a sum: withheld
    assert len(r["summary"]["tasks"]) == api.MAX_TASKS and r["status"] == "partial"


def test_wal_reads_see_uncheckpointed_commits_and_leave_only_sidecars(api):
    """Consistency is not traded for fewer files: a committed row still in the WAL must be visible."""
    db = make_ledger(api.home)
    writer = core.connect_writer(db)  # stays open, so SQLite cannot checkpoint the WAL away
    try:
        before = api.get_summary()["summary"]["requests"]
        core.record(db, "post_api_request", {"api_request_id": "late-1", "started_at": 1_800_000_000, "ended_at": 1_800_000_001,
                                              "usage": {"input_tokens": 7, "output_tokens": 1, "cache_read_tokens": 0,
                                                        "cache_write_tokens": 0, "reasoning_tokens": 0, "prompt_tokens": 7}})
        assert api.get_summary()["summary"]["requests"] == before + 1
        sizes = {p.name: p.stat().st_size for p in db.parent.iterdir()}
        api.get_summary(); api.get_summary()
        assert {p.name: p.stat().st_size for p in db.parent.iterdir()} == sizes  # repeated reads add nothing
        assert set(sizes) <= {"ledger.sqlite3", "ledger.sqlite3-shm", "ledger.sqlite3-wal"}
    finally:
        writer.close()
