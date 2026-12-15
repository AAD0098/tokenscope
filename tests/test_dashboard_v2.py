"""v2 dashboard routes: handlers called directly against a synthetic Hermes home."""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
import types

import pytest

from test_dashboard_support import DASHBOARD
from test_v2 import NOW, call, make_home


@pytest.fixture
def api(tmp_path, monkeypatch):
    home = make_home(tmp_path)
    hc = types.ModuleType("hermes_constants")
    holder = {"home": home}
    hc.get_hermes_home = lambda: holder["home"]
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    spec = importlib.util.spec_from_file_location("ts_plugin_api_v2", DASHBOARD / "plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.home = home
    mod.switch = lambda name: holder.update(home=home if name == "default" else home / "profiles" / name)  # the host changes profile
    return mod


@pytest.fixture
def combined(api, monkeypatch):
    """The host authorizes every profile for a combined report (a separate, explicit choice)."""
    monkeypatch.setenv(api.COMBINED_ENV, "*")
    api.cache_clear()
    return api


def test_overview(combined):
    api = combined
    r = api.get_overview(scope="combined")
    assert r["status"] == "ok" and r["label"] == "proxy, not billing"
    assert r["today"]["calls"] == 4 and r["week"]["calls"] == 4
    assert {"weighted", "change_pct", "by_model", "by_profile", "by_project"} <= set(r["today"])
    assert api.get_overview()["today"]["calls"] == 2  # default: this profile only
    api.switch("coder")
    assert api.get_overview(profile="coder")["today"]["calls"] == 2 and api.get_overview(profile="default")["status"] == "error"
    projects = r["today"]["by_project"]  # same [name, percent] shape as by_model / by_profile
    assert projects and all(isinstance(n, str) and isinstance(v, int) and 0 <= v <= 100 for n, v in projects)


def test_tools(api):
    r = api.get_tools()
    names = {t["tool"]: t for t in r["tools"]}
    assert names["read_file"]["calls"] == 2 and names["mcp:cce"]["upper_bound"] is True
    assert r["cce_calls"] == 1 and r["terminal_families"] == []


def test_waste(api):
    r = api.get_waste()
    kinds = {f["kind"]: f for f in r["findings"]}
    assert kinds["repeated_file_reads"]["what"] == "repeated file reads"
    assert all({"what", "tokens", "fix"} <= set(f) for f in r["findings"])


def test_context_per_profile_main_first_and_sid8_only(combined):
    api = combined
    call(api.home / "profiles" / "coder" / "tokenscope" / "ledger.sqlite3", 30, "kid", NOW - 5, NOW - 4, 130_000)  # newest call overall
    r = api.get_context(scope="combined")
    assert r["status"] == "ok" and r["profile"] == "default" and r["context_tokens"] == 50_000  # hub chat leads, not the newer coder call
    assert [c["profile"] for c in r["chats"]] == ["default", "coder"] and r["chats"][0]["main"] and not r["chats"][1]["main"]
    assert r["chats"][1]["status"] == "handoff soon" and r["chats"][1]["pct"] == 81
    assert (r["cap"], r["handoff_soon"], r["handoff_now"]) == (160_000, 120_000, 150_000)
    text = json.dumps(r)
    assert all(re.fullmatch(r"[0-9a-f]{8}", c["session"]) for c in r["chats"])
    assert not any(raw in text for raw in ('"hub"', '"kid"', '"solo"'))
    assert api.get_context(profile="default")["context_tokens"] == 50_000
    api.switch("coder")
    assert [c["profile"] for c in api.get_context(profile="coder")["chats"]] == ["coder"]


def test_context_top_three_by_recency(combined):
    api = combined
    for i, name in enumerate(("a", "b", "c")):
        (api.home / "profiles" / name).mkdir()
        call(api.home / "profiles" / name / "tokenscope" / "ledger.sqlite3", 20 + i, "s" + name, NOW - 50 + i, NOW - 49 + i, 1000)
    api.cache_clear()
    assert [c["profile"] for c in api.get_context(scope="combined")["chats"]] == ["default", "c", "b"]


def test_default_scope_is_the_active_profile_and_all_1_cannot_widen_it(api):
    ok = {"mode": "profile", "profile": "default", "combined_available": False}
    assert api.get_overview()["scope"] == ok
    r = api.get_overview(all_profiles=True)  # legacy all=1: accepted, ignored
    assert r["scope"] == ok and r["today"]["calls"] == 2
    assert api.get_overview(profile="default", all_profiles=True)["scope"] == ok
    assert api.get_overview(profile="coder", all_profiles=True) == {"status": "error", "issues": ["unknown profile"]}  # not authorized
    assert api.get_overview(profile="not-a-profile", all_profiles=True)["status"] == "error"


def test_combined_needs_host_authorization_and_is_explicit(api, monkeypatch):
    assert api.get_overview(scope="combined") == {"status": "error", "issues": ["combined scope is not authorized by the host"]}
    monkeypatch.setenv(api.COMBINED_ENV, "nope-not-a-profile")  # a name that is not a profile grants nothing
    assert api.get_overview(scope="combined")["status"] == "error"
    monkeypatch.setenv(api.COMBINED_ENV, "coder")
    r = api.get_overview(scope="combined")
    assert r["scope"] == {"mode": "combined", "profile": None, "profiles": ["default", "coder"], "combined_available": True}
    assert r["today"]["calls"] == 4
    assert api.get_overview()["scope"]["mode"] == "profile" and api.get_overview()["today"]["calls"] == 2  # default stays scoped
    assert api.get_overview(scope="combined", profile="default")["scope"]["mode"] == "profile"  # a named profile wins over combined
    assert api.get_overview(scope="bogus")["issues"] == ["unknown scope"]


def test_unknown_profile_does_not_list_names(api):
    bad = api.get_context(profile="../x")
    assert bad == {"status": "error", "issues": ["unknown profile"]} and "coder" not in json.dumps(bad)


def test_duplicate_profile_param_and_all_param_over_http(api):
    """Query-string handling through the real FastAPI routing (no httpx needed): the last duplicate wins, all=1 beats both."""
    import asyncio
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(api.router)

    def get(qs):
        out = {}

        async def send(m):
            out.setdefault("status", m.get("status"))
            out["body"] = out.get("body", b"") + m.get("body", b"")

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {"type": "http", "method": "GET", "path": "/overview", "query_string": qs.encode(), "headers": [],
                 "http_version": "1.1", "scheme": "http", "server": ("t", 80), "client": ("c", 1), "root_path": ""}
        asyncio.run(app(scope, receive, send))
        return out["status"], json.loads(out["body"])

    assert get("profile=default&profile=nope")[1]["status"] == "error"
    assert get("profile=nope&profile=default")[1]["scope"]["profile"] == "default"
    code, body = get("profile=nope&profile=nope2&all=1")
    assert code == 200 and body["status"] == "error"  # all=1 never rescues an unusable profile
    assert get("profile=coder&all=1")[1]["issues"] == ["unknown profile"]  # nor reaches another profile
    code, body = get("all=1")
    assert code == 200 and body["scope"]["mode"] == "profile" and body["scope"]["profile"] == "default" and body["today"]["calls"] == 2
    assert get("scope=combined&all=1")[1]["issues"] == ["combined scope is not authorized by the host"]


def test_profile_dirs_failure_is_status_error_not_500(api, monkeypatch):
    from tokenscope import sources

    def boom(*a, **k):
        raise OSError("disk gone: C:/secret/path")

    monkeypatch.setattr(sources, "profile_dirs", boom)
    for r in (api.get_overview(profile="coder"), api.get_context(), api.get_recommendations(all_profiles=True)):  # noqa: E501
        assert r["status"] == "error" and r["issues"][0].endswith("raised OSError") and "secret" not in json.dumps(r)


def test_import_failure_names_the_exception_class(api, monkeypatch):
    import tokenscope
    monkeypatch.delattr(tokenscope, "dashboard_data", raising=False)
    monkeypatch.setitem(sys.modules, "tokenscope.dashboard_data", None)  # `from tokenscope import dashboard_data` -> ImportError
    r = api.get_waste()
    assert r["status"] == "unavailable" and re.search(r"\(\w+Error\)$", r["issues"][0])


def test_tools_payload_has_no_terminal_arguments(api):
    with sqlite3.connect(api.home / "state.db") as c:
        tc = json.dumps([{"id": "t1", "function": {"name": "terminal", "arguments": json.dumps({"command": "ghp_TOPSECRET123 --token hunter2"})}}])
        c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) VALUES ('hub','assistant','',NULL,?,NULL,?)", (tc, NOW - 300))
        c.execute("INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp) VALUES ('hub','tool',?,?,NULL,'terminal',?)", ("z" * 400, "t1", NOW - 299))
    r = api.get_tools()
    text = json.dumps(r)
    assert "TOPSECRET" not in text and "hunter2" not in text and "ghp_" not in text
    assert [f["family"] for f in r["terminal_families"]] == ["other"]  # an unseen first word is bucketed, never named


def test_windows_unknown_without_limits(api):
    r = api.get_windows()
    w = r["routes"]["p"]["5h"]
    assert r["status"] == "ok" and w["limit"] == "unknown" and w["pct_of_limit"] == "unknown" and w["used"] > 0


def test_recommendations(api):
    call(api.home / "tokenscope" / "ledger.sqlite3", 9, "hub", NOW - 100, NOW - 99, 130_000)  # newest default call: 130K
    r = api.get_recommendations()
    recs = r["recommendations"]
    assert 1 <= len(recs) <= 5 and [x["rank"] for x in recs] == list(range(1, len(recs) + 1))
    assert all({"kind", "title", "evidence", "action", "confidence"} <= set(x) for x in recs)
    assert {x["confidence"] for x in recs} <= {"measured", "estimate"}
    assert recs[0]["kind"] == "context" and recs[0]["title"].startswith("Your main chat")  # >= 120K is always first
    text = json.dumps(recs).lower()
    assert "secret reply" not in text and "saving" not in text and "$" not in text


def test_recommendation_order_is_the_fixed_priority(api, monkeypatch):
    from tokenscope import attrib, dashboard_data as dd, summary
    fake_waste = {"findings": [
        {"kind": "results_over_20k_tokens", "count": 1, "tokens": 9_999_999_999, "worst": "x"},  # biggest number must not win
        {"kind": "repeated_file_reads", "count": 1, "tokens": 5, "worst": "f.py x2"},
        {"kind": "idle_gap_cache_rebuilds", "count": 1, "tokens": 1, "worst": ">1h"}]}
    monkeypatch.setattr(attrib, "waste_report", lambda *a, **k: fake_waste)
    monkeypatch.setattr(attrib, "tools_report", lambda *a, **k: {"tools": [dict(tool="terminal", reread_tokens=500_000, upper_bound_calls=1)]})
    monkeypatch.setattr(dd.sources, "load_tool_results", lambda *a, **k: [dict(chars=4_000_000, later_calls=1)])
    monkeypatch.setattr(attrib, "projects_report", lambda *a, **k: {"projects": [dict(project=attrib.NO_PROJECT, weighted=90), dict(project="p", weighted=10)]})
    chat = lambda tokens, status: [dict(main=True, profile="default", context_tokens=tokens, cap=160_000, pct=76, status=status)]
    monkeypatch.setattr(summary, "context_chats", lambda *a, **k: chat(121_000, "handoff soon"))
    order = [x["kind"] for x in dd.recommendations(api.home, None, 7, NOW)["recommendations"]]
    assert order == ["context", "home_folder", "idle_gap_cache_rebuilds", "tool_reread", "repeated_file_reads"]  # 5 shown; oversized results cut
    monkeypatch.setattr(summary, "context_chats", lambda *a, **k: chat(119_999, "ok"))
    assert "context" not in [x["kind"] for x in dd.recommendations(api.home, None, 7, NOW)["recommendations"]]


def test_cache_and_days_clamp(api, monkeypatch):
    first = api.get_waste()
    assert api.get_waste() is first  # served from cache inside the TTL
    monkeypatch.setattr(api, "CACHE_TTL", 0)
    assert api.get_waste() is not first
    assert api.get_waste(days=10_000)["days"] == 90 and api.get_waste(days=-5)["days"] == 1
    assert api.get_waste(days=0)["days"] == 1 and api.get_tools(days=0)["days"] == 1 and api.get_recommendations(days=0)["days"] == 1
    assert api.get_overview(days=0)["week_days"] == 1


def test_summary_route_still_routed(api):
    assert api.get_summary()["status"] in {"ok", "partial", "empty"}  # the root ledger exists in the synthetic home
    assert {r.path for r in api.router.routes} >= {"/summary", "/overview", "/tools", "/waste", "/context", "/windows",
                                                    "/recommendations"}


def test_idle_chat_never_leads_or_recommends(api):
    from tokenscope import dashboard_data as dd, summary
    late = NOW + 7 * 3600  # everything in make_home is now more than 6 hours old
    r = dd.context(api.home, None, late)
    assert r["status"] == "idle" and all(c["status"] == "idle" for c in r["chats"]) and r["stale_s"] == summary.STALE_S
    assert "context" not in [x["kind"] for x in dd.recommendations(api.home, None, 7, late)["recommendations"]]
    call(api.home / "profiles" / "coder" / "tokenscope" / "ledger.sqlite3", 30, "kid2", late - 60, late - 59, 170_000)
    r = dd.context(api.home, None, late)  # a fresh chat leads even though the stale default would be pinned first
    assert [c["profile"] for c in r["chats"]] == ["coder", "default"] and r["chats"][1]["status"] == "idle" and r["chats"][1]["main"]
    rec = next(x for x in dd.recommendations(api.home, None, 7, late)["recommendations"] if x["kind"] == "context")
    assert rec["evidence"]["profile"] == "coder" and rec["evidence"]["pct"] == 106  # >100%: the cap is not a hard limit


def test_context_rec_is_never_served_from_the_recommendation_cache(api):
    from tokenscope import dashboard_data as dd
    late = NOW + 7 * 3600
    cached = dd.recommendations(api.home, None, 7, late, context=False)  # what the route caches
    assert "context" not in [r["kind"] for r in cached["recommendations"]]
    call(api.home / "profiles" / "coder" / "tokenscope" / "ledger.sqlite3", 30, "kid3", late - 60, late - 59, 170_000)
    fresh = dd.with_context(cached, api.home, None, late)  # the chat got hot after the cache was filled
    assert fresh["recommendations"][0]["kind"] == "context" and [r["rank"] for r in fresh["recommendations"]] == list(range(1, len(fresh["recommendations"]) + 1))
    assert "context" not in [r["kind"] for r in cached["recommendations"]]  # the cached payload is untouched


def test_context_route_is_not_cached(api):
    assert api.get_context()["chats"][0]["age_s"] is not None and "context" not in {k[0] for k in api._routes().keys()}


def test_breakdowns_total_100_with_other_row(api):
    from tokenscope.dashboard_data import to_100
    assert to_100([["a", 50], ["b", 20], ["c", 10]], True) == [["a", 50], ["b", 20], ["c", 10], ["other", 20]]
    assert to_100([["a", 50], ["b", 49]], True) == [["a", 50], ["b", 49], ["other", 1]] and to_100([["a", 51], ["b", 50]], True) == [["a", 50], ["b", 50]] and to_100([["a", 60], ["b", 41]]) == [["a", 59], ["b", 41]] and to_100([]) == []
    assert to_100([["a", 50], ["b", 49]]) == [["a", 51], ["b", 49]] and to_100([["a", 34], ["b", 33], ["c", 33]]) == [["a", 34], ["b", 33], ["c", 33]]  # no cut: drift, no 'other'
    assert to_100([["a", 0], ["b", 0]], True) == [["a", 0], ["b", 0]] and to_100([["a", 0]]) == [["a", 0]]  # zero weight is never 'other 100%'
    r = api.get_overview()["week"]
    for key in ("by_model", "by_profile", "by_project"):
        assert sum(p for _, p in r[key]) == 100, key


def test_unattributed_weight_becomes_other_row(api, monkeypatch):
    from tokenscope import dashboard_data, summary
    d = dict(calls=1, weighted=100, prev_weighted=None, change_pct=None, by_model=[['m', 100]], by_profile=[['p', 100]],
             by_project=[['a', 50], ['b', 20]], truncated=dict(by_model=False, by_profile=False, by_project=False))
    monkeypatch.setattr(summary, 'build', lambda *a, **k: d)
    assert dashboard_data.overview('x')['week']['by_project'] == [['a', 50], ['b', 20], ['other', 30]]
