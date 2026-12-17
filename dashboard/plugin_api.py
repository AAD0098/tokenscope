"""TokenScope dashboard backend, mounted by Hermes at /api/plugins/tokenscope/.

Read-only routes: GET /summary, plus the v2 routes /overview /tools /waste /context /windows
/recommendations /models /sessions /trend /anomalies (docs/dashboard-v2-api.md). They report the host's active profile only;
?all=1 is ignored, and ?scope=combined works only for profiles the host authorizes. The host's auth middleware guards every
/api/plugins/* path; nothing here is public. The ledger is always
``<profile home>/tokenscope/ledger.sqlite3`` -- no id, path or query parameter
from the request ever reaches the filesystem or the database.

The response ``status`` tells the page what it may claim:
  missing      no ledger file yet (nothing was measured; never shown as zeros)
  unavailable  tokenscope.core cannot be imported / has no summary()
  error        summary() raised
  partial      summary() answered but a counter / the task list / field_coverage is absent or invalid
  empty        valid ledger, zero requests recorded
  ok           every field present and consistent
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Query

from hermes_constants import get_hermes_home

router = APIRouter()

# The host's Python (not the one tokenscope was pip-installed into) runs this file. In a plugin install the package
# sits one level up (<plugin>/tokenscope). Load exactly that package by path, so the tab always matches the plugin
# version even if an older copy is pip-installed or a ./tokenscope folder sits in the working directory. (Hermes
# imports the plugin entry as hermes_plugins.<slug>, never as "tokenscope".) The plugin folder itself never goes on
# sys.path, so its other folders (tests, scripts, ...) cannot shadow host modules.
_REPO = Path(__file__).resolve().parents[1]


def _load_sibling_package():
    init = _REPO / "tokenscope" / "__init__.py"
    loaded = sys.modules.get("tokenscope")
    if not init.is_file() or (loaded is not None and Path(getattr(loaded, "__file__", "") or "").resolve() == init.resolve()):
        return
    if loaded is not None:  # another copy (pip-installed, cwd folder): replace it for this host process
        for name in [n for n in sys.modules if n == "tokenscope" or n.startswith("tokenscope.")]:
            sys.modules.pop(name, None)
    try:
        spec = importlib.util.spec_from_file_location("tokenscope", init, submodule_search_locations=[str(init.parent)])
        module = importlib.util.module_from_spec(spec)
        sys.modules["tokenscope"] = module
        spec.loader.exec_module(module)
    except Exception:  # routes report status 'unavailable' instead of failing to mount
        for name in [n for n in sys.modules if n == "tokenscope" or n.startswith("tokenscope.")]:
            sys.modules.pop(name, None)


_load_sibling_package()

# Token sums are nullable: None means "no request reported this field" (unknown), never zero. Each is paired
# with ``field_coverage[field]``, the number of requests that reported it; ``requests`` is the denominator.
# 0 < coverage < requests is a partial sum (a lower bound); coverage == requests is complete (0 is then a real zero).
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens", "reasoning_tokens")
REQUIRED = ("input_tokens", "output_tokens", "cached_input_tokens")  # the contract; the other two are optional
COVERAGE_INTS = ("requests", "with_usage", "without_usage", "failed", "auxiliary")
MAX_TASKS = 200  # shortcut: the page has no pagination; raise with it
MAX_TEXT = 200
LEDGER_REL = "tokenscope/ledger.sqlite3"


def _count(v):
    # bool is an int subclass; True is not a token count.
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _scalar(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    if isinstance(v, str):
        return v[:MAX_TEXT]
    return None  # nested structures are dropped, not forwarded


def _field_coverage(raw, requests, row, where):
    """-> (whitelisted {token field: reported request count | None} | None, issues).

    Counts are validated against ``requests`` and against the sums they describe, because a value the
    coverage cannot support is withheld rather than shown: coverage 0 with a sum, or a null with coverage > 0,
    or more reporters than requests, is a ledger inconsistency, not data.
    """
    fc = raw.get("field_coverage")
    if not isinstance(fc, dict):
        return None, []
    out, issues = {}, []
    for k in TOKEN_FIELDS:
        n = _count(fc.get(k))
        if n is not None and requests is not None and n > requests:
            n, why = None, f"{where}{k} coverage exceeds requests"
        elif n is not None and (n == 0) != (row.get(k) is None):
            n, why = None, f"{where}{k} coverage disagrees with its sum"
        else:
            why = None if n is not None or k not in fc else f"{where}{k} coverage is not a non-negative integer"
        if why:
            issues.append(why)
            row[k] = None  # the sum can no longer be trusted
        out[k] = n
    return out, issues


def _task(t):
    row = {str(k)[:64]: _scalar(v) for k, v in t.items() if isinstance(k, str) and _scalar(v) is not None}
    row.pop("field_coverage", None)
    fc, issues = _field_coverage(t, row.get("requests"), row, f"task {str(row.get('task_id', ''))[:40]!r}: ")
    if fc is not None:
        row["field_coverage"] = fc
    return {k: v for k, v in row.items() if v is not None or k == "field_coverage"}, issues


def _coverage(raw):
    """What the ledger saw, so totals are never read as account totals. None when not reported."""
    c = raw.get("coverage")
    if not isinstance(c, dict):
        return None
    attr = c.get("attribution")
    return {
        **{k: _count(c.get(k)) for k in COVERAGE_INTS if k != "requests"},
        "scope": c["scope"][:MAX_TEXT] if isinstance(c.get("scope"), str) else None,
        "account_complete": c.get("account_complete") is True,
        "attribution": {k: _count(attr.get(k)) for k in ("explicit", "inferred", "unallocated")}
        if isinstance(attr, dict) else None,
    }


def normalize(raw):
    """-> (summary | None, issues). Never trusts the shape of ``raw``."""
    if not isinstance(raw, dict):
        return None, ["summary() did not return an object"]
    issues, out = [], {}
    out["requests"] = _count(raw.get("requests"))
    if out["requests"] is None:
        issues.append("requests is " + ("missing" if "requests" not in raw else "not a non-negative integer"))
    for k in TOKEN_FIELDS:
        out[k] = _count(raw.get(k))
        # null is legitimate here (no request reported it); an absent or malformed key is not.
        if out[k] is None and k in REQUIRED and k in raw and raw[k] is not None:
            issues.append(f"{k} is not a non-negative integer")
        elif out[k] is None and k in REQUIRED and k not in raw:
            issues.append(f"{k} is missing")
    out["coverage"] = _coverage(raw)
    out["field_coverage"], fc_issues = _field_coverage(raw, out["requests"], out, "")
    issues += fc_issues
    if out["field_coverage"] is None and out["requests"]:
        issues.append("field_coverage is missing; unknown and zero token totals cannot be told apart")
    tasks = raw.get("tasks")
    if not isinstance(tasks, list):
        out["tasks"], out["tasks_total"] = None, None
        issues.append("tasks is " + ("missing" if "tasks" not in raw else "not a list"))
    else:
        pairs = [_task(t) for t in tasks if isinstance(t, dict)]
        good = [p[0] for p in pairs]
        if len(good) != len(tasks):
            issues.append(f"{len(tasks) - len(good)} task entries were not objects and were skipped")
        out["tasks_total"] = len(good)
        out["tasks"] = good[:MAX_TASKS]
        for _, i in pairs[:MAX_TASKS]:
            issues += i
        if len(good) > MAX_TASKS:
            issues.append(f"showing the first {MAX_TASKS} of {len(good)} tasks")
        if good and any("field_coverage" not in t for t in good[:MAX_TASKS]) and out["requests"]:
            issues.append("task field_coverage is missing; per-task token cells are shown as not reported")
    # input_tokens is the whole prompt; cache read/write are parts of it. Parts larger than the whole is
    # a ledger inconsistency, so the split is withheld instead of drawn.
    i, c, w = out["input_tokens"], out["cached_input_tokens"], out["cache_write_tokens"] or 0
    if i is not None and c is not None and c + w > i:
        out["cached_input_tokens"] = out["cache_write_tokens"] = None
        if out["field_coverage"]:
            out["field_coverage"]["cached_input_tokens"] = out["field_coverage"]["cache_write_tokens"] = None
        issues.append("cached tokens exceed input_tokens; cache split withheld")
    return out, issues


def _reply(status, summary=None, issues=()):
    return {"status": status, "summary": summary, "issues": list(issues), "ledger": LEDGER_REL}


@router.get("/summary")
def get_summary():
    db = get_hermes_home() / "tokenscope" / "ledger.sqlite3"
    # Never create the ledger or its directory from a GET.
    if db.is_symlink() or not db.is_file():
        return _reply("missing")
    try:
        from tokenscope.core import summary
    except Exception as exc:  # health: allow BLE001 -- class name only
        return _reply("unavailable", issues=[f"tokenscope.core could not be imported by the dashboard process ({type(exc).__name__})"])
    try:
        raw = summary(db)
    except Exception as exc:  # health: allow BLE001 -- message may hold paths; class name only
        return _reply("error", issues=[f"summary() raised {type(exc).__name__}"])
    out, issues = normalize(raw)
    if out is None:
        return _reply("error", issues=issues)
    if issues:
        return _reply("partial", out, issues)
    if out["requests"] == 0 and not out["tasks"] and not any(out[k] for k in TOKEN_FIELDS):
        return _reply("empty", out)
    return _reply("ok", out)

@router.get("/cachebust")
def get_cachebust():
    """Cache-rebuild causes for this profile's ledger (docs/cache-bust.md). Keyed hashes only; no text."""
    db = get_hermes_home() / "tokenscope" / "ledger.sqlite3"
    if db.is_symlink() or not db.is_file():
        return {"status": "missing"}
    try:
        from tokenscope.cachebust import report
    except Exception as exc:  # health: allow BLE001 -- class name only
        return {"status": "unavailable", "issues": [f"tokenscope.cachebust could not be imported by the dashboard process ({type(exc).__name__})"]}
    try:  # same bounded, single-flight cache as the v2 routes
        with _busy():
            return _routes().get_or_compute(("cachebust", str(db)), lambda: {"status": "ok", **report(db)})
    except Exception as exc:  # health: allow BLE001 -- class name only
        return {"status": "error", "issues": [f"cachebust raised {type(exc).__name__}"]}


# ---- v2 routes: aggregates over the active profile (or a host-authorized combined set); nothing from the request reaches a path or SQL ----
CACHE_TTL = 30  # seconds a route payload is fresh: repeated page loads inside it are free
# Seconds past CACHE_TTL a payload may still be shown (with its age) while it is recomputed in the background. Revisits
# then render at once instead of re-running the analytics; a payload older than CACHE_TTL + CACHE_STALE is recomputed
# before it is shown. 0 turns stale serving off (every call past CACHE_TTL waits for a fresh computation).
CACHE_STALE = 900
# Payloads are aggregates of at most a few KB (4.1 KB measured for /optimise), so an entry bound alone keeps this
# under ~1 MB; keys are route x profile set x clamped days (a profile switch can never hit another profile's entry). One computation per key at a time (single flight).
ROUTE_CACHE_MAX = 256
_route_cache = None
_init_guard = threading.Lock()
SCAN_IDLE_GRACE = 5.0  # seconds without a running route before the shared scans are released
_active = 0  # routes running right now
_idle_timer = None
_active_guard = threading.Lock()


def _routes():
    global _route_cache
    if _route_cache is None:
        with _init_guard:  # two first requests must share one cache (and so one flight)
            if _route_cache is None:
                from tokenscope.ttlcache import TTLCache
                _route_cache = TTLCache(ttl=CACHE_TTL, max_entries=ROUTE_CACHE_MAX, name="routes", stale=CACHE_STALE)
    _route_cache.ttl = CACHE_TTL  # a no-op unless CACHE_TTL changed (then entries stored under the old TTL go)
    _route_cache.stale = CACHE_STALE
    return _route_cache


def _release_scans():
    src = sys.modules.get("tokenscope.sources")
    if src is not None and hasattr(src, "scan_cache_clear"):
        src.scan_cache_clear()


def _release_if_idle():
    global _idle_timer
    with _active_guard:
        _idle_timer = None
        if _active == 0:
            _release_scans()


_refresher = None  # one worker: background refreshes run one at a time and never compete with each other


def _background(fn):
    """Run a stale payload's refresh off the request thread. One worker, so a revisit that finds every route stale
    queues their refreshes instead of running seven analytics at once next to the requests being served; each runs
    inside _busy, so they share one scan exactly as a page load does."""
    global _refresher
    if _refresher is None:
        with _init_guard:
            if _refresher is None:
                from concurrent.futures import ThreadPoolExecutor
                _refresher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tokenscope-refresh")

    def run():
        with _busy():
            fn()
    _refresher.submit(run)


class _busy:
    """Counts running routes. SCAN_IDLE_GRACE after the last one finishes, the shared ledger/state.db scans are
    dropped: they exist so routes of one page load share a scan, and a browser staggers those requests (connection
    limit, script order), so releasing at the first idle instant would make each route rescan. The small route
    payloads stay cached for CACHE_TTL. At most one timer exists; new activity cancels it."""

    def __enter__(self):
        global _active, _idle_timer
        with _active_guard:
            _active += 1
            if _idle_timer is not None:
                _idle_timer.cancel()
                _idle_timer = None

    def __exit__(self, *exc):
        global _active, _idle_timer
        with _active_guard:
            _active -= 1
            if _active == 0 and _idle_timer is None:
                if SCAN_IDLE_GRACE <= 0:
                    _release_scans()
                else:
                    _idle_timer = threading.Timer(SCAN_IDLE_GRACE, _release_if_idle)
                    _idle_timer.daemon = True
                    _idle_timer.start()


def cache_clear():
    """Drop every cached route payload and shared scan."""
    global _idle_timer
    if _route_cache is not None:
        _route_cache.clear()
    with _active_guard:
        if _idle_timer is not None:
            _idle_timer.cancel()
            _idle_timer = None
    _release_scans()


def cache_stats():
    """Counters only -- no keys, profile names, paths or payloads (safe to show)."""
    src = sys.modules.get("tokenscope.sources")
    return {"routes": _routes().stats(),
            "scans": src.scan_cache_stats() if src is not None and hasattr(src, "scan_cache_stats") else None,
            "active_routes": _active}


def _root():
    """Hermes root: the profile dir's grandparent when running inside profiles/<name>."""
    h = get_hermes_home()
    return h.parent.parent if h.parent.name == "profiles" else h


COMBINED_ENV = "TOKENSCOPE_COMBINED_PROFILES"  # host-set, never from a request: "*" or comma-separated profile names


def _active_profile():
    """The one profile this host process serves: its home's folder name under profiles/, else 'default'."""
    h = get_hermes_home()
    return h.name if h.parent.name.lower() == "profiles" else "default"


def _authorized_extra(known, active):
    """Other profiles the host has authorized for a combined report (``TOKENSCOPE_COMBINED_PROFILES``). Unset or
    empty: none. Only names that exist are returned, so a typo or a stale entry grants nothing."""
    raw = os.environ.get(COMBINED_ENV, "").strip()
    if not raw:
        return set()
    names = set(known) if raw == "*" else {t.strip() for t in raw.split(",") if t.strip()} & set(known)
    return names - {active}


def _resolve_scope(sources, root, profile, scope):
    """-> (only, scope payload) or (None, error text). Default and ``profile=`` mean the active profile and nothing
    else; ``profile=`` naming any other profile is refused, whether or not it exists or the host listed it. Foreign data
    comes only through ``scope=combined``, a separate explicit choice that needs the host's allow-list; naming the
    active profile always wins over it. ``all=1`` is not read here at all."""
    known = {n for n, _ in sources.profile_dirs(root)}
    active = _active_profile()
    extra = _authorized_extra(known, active)
    avail = bool(extra)
    if profile:
        if profile != active:  # same answer for unknown and foreign: no name is confirmed
            return None, "unknown profile"
        return [profile], {"mode": "profile", "profile": profile, "combined_available": avail}
    if scope == "combined":
        if not avail:
            return None, "combined scope is not authorized by the host"
        only = [active, *sorted(extra)]
        return only, {"mode": "combined", "profile": None, "profiles": only, "combined_available": True}
    if scope not in (None, "", "profile"):
        return None, "unknown scope"
    return [active], {"mode": "profile", "profile": active, "combined_available": avail}


def _v2(refresh, name, profile, scope, days, build, fresh=None):
    """Scope: the host's active profile by default; ``profile=`` may name another only if the host authorized it;
    ``scope=combined`` is an explicit opt-in the host must have authorized. The scope actually used is returned as
    ``scope`` and is what the page shows."""
    try:
        from tokenscope import dashboard_data, sources
        sources.SCAN_TTL = CACHE_TTL  # routes load the same ledgers/state.db at once: share one scan, never repeat it
    except Exception as exc:  # health: allow BLE001 -- class name only
        return {"status": "unavailable", "issues": [f"tokenscope could not be imported by the dashboard process ({type(exc).__name__})"]}
    try:
        root = _root()
        only, info = _resolve_scope(sources, root, profile, scope)
        if only is None:
            return {"status": "error", "issues": [info]}
        days = dashboard_data.clamp_days(days)

        def compute():
            return {"status": "ok", "scope": info, **build(dashboard_data, root, only, days)}
        with _busy():
            # context carries chat age: never cached. Everything else is cached per route + profile set + days:
            # fresh for CACHE_TTL, then served stale (labelled `data_age_s`) for up to CACHE_STALE while ONE background
            # refresh per key recomputes it, so revisiting the tab never waits on analytics it has already shown.
            # refresh=1 (the Refresh button) never gets a stale payload: it computes, or waits for the running refresh.
            if name == "context":
                out = compute()
            elif refresh:
                out = _routes().get_or_compute((name, str(root), tuple(only), days), compute)
            else:
                out, age = _routes().get_or_refresh((name, str(root), tuple(only), days), compute, _background)
                if age >= CACHE_TTL:
                    out = {**out, "data_age_s": round(age)}
            return fresh(dashboard_data, root, only, out) if fresh else out
    except Exception as exc:  # health: allow BLE001 -- class name only
        return {"status": "error", "issues": [f"{name} raised {type(exc).__name__}"]}


@router.get("/diagnostics")
def get_diagnostics():
    """Cache counters for the two dashboard caches (docs/dashboard-v2-api.md). Counts only; nothing identifying."""
    try:
        return {"status": "ok", **cache_stats()}
    except Exception as exc:  # health: allow BLE001 -- class name only
        return {"status": "error", "issues": [f"diagnostics raised {type(exc).__name__}"]}


# `all` is a legacy query parameter name (older pages always sent all=1). It is accepted and has no effect: widening
# is only ever `scope=combined`, and only where the host authorizes it. The Python name avoids shadowing the builtin.
AllProfiles = Annotated[bool, Query(alias="all")]


@router.get("/overview")
def get_overview(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "overview", profile, scope, days, lambda d, h, o, n: d.overview(h, o, n))


@router.get("/tools")
def get_tools(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "tools", profile, scope, days, lambda d, h, o, n: d.tools(h, o, n))


@router.get("/waste")
def get_waste(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "waste", profile, scope, days, lambda d, h, o, n: d.waste(h, o, n))


@router.get("/models")
def get_models(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "models", profile, scope, days, lambda d, h, o, n: d.models(h, o, n))


@router.get("/sessions")
def get_sessions(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "sessions", profile, scope, days, lambda d, h, o, n: d.sessions(h, o, n))


@router.get("/trend")
def get_trend(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 14, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "trend", profile, scope, days, lambda d, h, o, n: d.trend(h, o, n))


@router.get("/anomalies")
def get_anomalies(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 28, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "anomalies", profile, scope, days, lambda d, h, o, n: d.anomalies_report(h, o, n))


@router.get("/context")
def get_context(profile: str | None = None, all_profiles: AllProfiles = False, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "context", profile, scope, 1, lambda d, h, o, n: d.context(h, o))


@router.get("/windows")
def get_windows(profile: str | None = None, all_profiles: AllProfiles = False, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "windows", profile, scope, 1, lambda d, h, o, n: d.windows(h, o))


@router.get("/optimise")
def get_optimise(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "optimise", profile, scope, days, lambda d, h, o, n: d.optimise(h, o, n))


@router.get("/recommendations")
def get_recommendations(profile: str | None = None, all_profiles: AllProfiles = False, days: int = 7, scope: str | None = None, refresh: bool = False):
    return _v2(refresh, "recommendations", profile, scope, days, lambda d, h, o, n: d.recommendations(h, o, n, context=False),
               fresh=lambda d, h, o, out: d.with_context(out, h, o))  # the context rec depends on chat age: never cached
