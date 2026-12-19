"""Dashboard backend benchmark: the page's seven routes against a Hermes home, measured in fresh processes.

    python scripts/bench_dashboard.py --home DIR [--samples 5] [--json out.json] [--repo PATH]
    python scripts/bench_dashboard.py --home DIR --soak 1000 [--json out.json]

Each sample runs in its own interpreter, so "cold" means a cold *process* (fresh imports, empty caches); the OS file
cache is warm after the first sample (say so when you quote a number). Per sample it records:

  cold   the page's seven routes fired at once (FastAPI runs sync routes in a thread pool, so they really overlap)
  warm   the same seven again inside the cache TTL
  stale  the same seven after every cache was invalidated (what a refresh after the TTL costs)

plus loader calls (ledger / state.db scans), SQLite connections opened, SQL statements run, rows returned by the
loaders, and peak / end Python allocations (tracemalloc, a separate pass because tracing slows the code ~2x).

``--soak N`` runs N refresh cycles that switch profile and date range (seeded), firing a random subset of routes
concurrently, and samples retained allocations, RSS, cache/lock entry counts, threads and open handles every 10%.
``--repo`` benchmarks another checkout (e.g. a worktree of main) with this same harness: that is the before/after.
Nothing is sent anywhere and no row content is printed: only counts and timings.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gc
import importlib.util
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
PAGE = (('recommendations', dict(days=7)), ('context', {}), ('overview', dict(days=7)), ('tools', dict(days=7)),
        ('waste', dict(days=7)), ('windows', {}), ('optimise', dict(days=7)))
ROUTES = dict(overview='get_overview', tools='get_tools', waste='get_waste', models='get_models', sessions='get_sessions',
              trend='get_trend', anomalies='get_anomalies', context='get_context', windows='get_windows',
              optimise='get_optimise', recommendations='get_recommendations', cachebust='get_cachebust')


# ---- process metrics (stdlib only) --------------------------------------------------------------------------
PHASES = ('cold', 'warm', 'stale', 'staggered')


def rss_mb():
    """(current, peak) resident set in MB. Windows: working set; Linux: /proc; macOS: peak only (current None)."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ('PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage',
                                               'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                                               'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        c = PMC()
        c.cb = ctypes.sizeof(c)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.WorkingSetSize / 1048576, c.PeakWorkingSetSize / 1048576
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576 if sys.platform == 'darwin' else 1024)
    try:
        with open('/proc/self/statm') as f:
            cur = int(f.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 1048576
    except OSError:
        cur = None
    return cur, peak


def open_handles():
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        n = wintypes.DWORD()
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(n))
        return n.value
    # Linux links /dev/fd to the per-process fd table; macOS has its own fdesc mount. A minimal
    # chroot or container without /dev/fd gets None (no handle count), fine for a dev benchmark.
    try:
        return len(os.listdir('/dev/fd'))
    except OSError:
        return None


# ---- child: load the plugin against `home`, instrumented ----------------------------------------------------
class Counters:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.connects = self.statements = 0
        self.loads, self.rows = {}, {}

    def add(self, kind, rows):
        with self.lock:
            self.loads[kind] = self.loads.get(kind, 0) + 1
            if rows is not None:
                self.rows[kind] = self.rows.get(kind, 0) + rows

    def snapshot(self):
        return dict(sqlite_connects=self.connects, sql_statements=self.statements, loads=dict(self.loads),
                    loaded_rows=dict(self.rows))


def load_plugin(repo, home):
    sys.path.insert(0, str(repo))
    import sqlite3
    c = Counters()
    real_connect = sqlite3.connect

    def connect(*a, **k):
        db = real_connect(*a, **k)
        with c.lock:
            c.connects += 1

        def trace(_stmt):
            with c.lock:
                c.statements += 1
        db.set_trace_callback(trace)
        return db
    sqlite3.connect = connect
    hc = types.ModuleType('hermes_constants')
    hc.get_hermes_home = lambda: Path(home)
    sys.modules['hermes_constants'] = hc
    spec = importlib.util.spec_from_file_location('ts_bench_plugin', Path(repo) / 'dashboard' / 'plugin_api.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from tokenscope import sources  # the copy the plugin loaded (by path, from `repo`)
    assert Path(sources.__file__).resolve().is_relative_to(Path(repo).resolve()), sources.__file__
    # Count the raw loaders (below any cache): one call here is one real scan of ledgers or state.db files.
    for name in ('_load_requests', '_load_tool_results', 'load_sessions', 'ledger_start', 'load_latency_rows',
                 '_load_sessions', '_ledger_start', '_load_latency_rows'):
        fn = sources.__dict__.get(name)
        if fn is None or getattr(fn, '_bench', False):
            continue

        def wrap(fn=fn, kind=name.lstrip('_')):
            def inner(*a, **k):
                out = fn(*a, **k)
                c.add(kind, len(out) if isinstance(out, (list, dict)) else None)
                return out
            inner._bench = True
            return inner
        setattr(sources, name, wrap())
    return mod, sources, c


def invalidate(mod, sources):
    """Drop every cached result (both versions): what the next request sees once the TTL has passed."""
    clear = getattr(mod, 'cache_clear', None)
    if callable(clear):
        clear()
    for name in ('_cache', '_scan'):
        for obj in (mod, sources):
            d = getattr(obj, name, None)
            if isinstance(d, dict):
                d.clear()


def fire(mod, routes, workers=8, stagger=0.0):
    """Fire routes at once (or ``stagger`` s apart, as a browser does); -> (total s, {route: s}, {route: status})."""
    t0 = time.perf_counter()
    lat, status = {}, {}

    def one(name, kw):
        s = time.perf_counter()
        out = getattr(mod, ROUTES[name])(**kw)
        lat[name] = time.perf_counter() - s
        status[name] = out.get('status') if isinstance(out, dict) else None
        return json.dumps(out, default=str)  # serialisation is part of what a request costs
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = []
        for n, kw in routes:
            futs.append((n, ex.submit(one, n, kw)))
            if stagger:
                time.sleep(stagger)
        sizes = {n: len(f.result()) for n, f in futs}
    return time.perf_counter() - t0, lat, status, sizes


def cache_entries(mod, sources):
    out = {}
    for obj, names in ((mod, ('_cache', '_flight')), (sources, ('_scan', '_scan_locks'))):
        for n in names:
            v = getattr(obj, n, None)
            if isinstance(v, dict):
                out[f'{obj.__name__.split(".")[-1]}.{n}'] = len(v)
    stats = getattr(mod, 'cache_stats', None)  # v0.8.2+: counters from the bounded caches
    if callable(stats):
        for cache, st in stats().items():
            if isinstance(st, dict):
                out.update({f'{cache}.{k}': st[k] for k in ('entries', 'weight', 'in_flight', 'evictions', 'expired')})
            else:
                out[cache] = st
    return out


def child_page(repo, home, trace):
    import tracemalloc
    mod, sources, c = load_plugin(repo, home)
    if trace:
        tracemalloc.start()
    res = {}
    for phase in PHASES:
        if phase in ('stale', 'staggered'):
            invalidate(mod, sources)
        c.reset()
        if trace:
            tracemalloc.reset_peak()
        # staggered: a browser sends the page's requests ~150 ms apart (connection limit, script order)
        total, lat, status, sizes = fire(mod, PAGE, stagger=0.15 if phase == 'staggered' else 0.0)
        res[phase] = dict(total_s=total, route_s=lat, status=status, bytes=sizes, **c.snapshot())
        if trace:
            cur, peak = tracemalloc.get_traced_memory()
            res[phase].update(py_current_mb=cur / 1048576, py_peak_mb=peak / 1048576)
    gc.collect()
    res['rss_mb'], res['peak_rss_mb'] = rss_mb()
    res['cache_entries'] = cache_entries(mod, sources)
    if trace:
        res['py_retained_mb'] = tracemalloc.get_traced_memory()[0] / 1048576
        grace = getattr(mod, 'SCAN_IDLE_GRACE', None)
        if grace:  # v0.8.2+: shared scans are released after this idle grace
            time.sleep(grace + 0.5)
            gc.collect()
            res['py_retained_idle_mb'] = tracemalloc.get_traced_memory()[0] / 1048576
    return res


def child_soak(repo, home, cycles, seed):
    import tracemalloc
    mod, sources, c = load_plugin(repo, home)
    profs = [None] + [n for n, _ in sources.profile_dirs(Path(home))][:6]
    rnd = random.Random(seed)
    names = [n for n in ROUTES if n != 'cachebust']
    samples, failures = [], 0
    tracemalloc.start()
    every = max(1, cycles // 10)
    for i in range(cycles + 1):
        if i % every == 0:
            gc.collect()
            cur, _ = tracemalloc.get_traced_memory()
            samples.append(dict(cycle=i, py_current_mb=round(cur / 1048576, 2), rss_mb=round(rss_mb()[0] or 0, 1),
                                threads=threading.active_count(), handles=open_handles(),
                                **cache_entries(mod, sources)))
        if i == cycles:
            break
        prof, days = rnd.choice(profs), rnd.randint(1, 90)
        if rnd.random() < 0.15:  # a profile name that does not exist: the error path must not retain anything either
            prof = f'nope{rnd.randint(0, 10 ** 6)}'
        picked = rnd.sample(names, 4)
        routes = [(n, {k: v for k, v in dict(profile=prof, days=days).items()
                       if k != 'days' or n not in ('context', 'windows')}) for n in picked]
        if rnd.random() < 0.3:
            invalidate(mod, sources) if rnd.random() < 0.2 else None
        _, _, status, _ = fire(mod, routes, workers=4)
        failures += sum(s == 'error' for s in status.values())
    return dict(cycles=cycles, seed=seed, error_responses=failures, samples=samples)


# ---- parent ---------------------------------------------------------------------------------------------------
def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, round(p * (len(xs) - 1))))] if xs else None


def summarise(samples):
    out = {}
    for phase in PHASES:
        tot = [s[phase]['total_s'] for s in samples]
        out[phase] = dict(total_median_s=statistics.median(tot), total_p95_s=q(tot, .95), total_min_s=min(tot),
                          total_max_s=max(tot), total_stdev_s=statistics.stdev(tot) if len(tot) > 1 else 0.0,
                          routes_median_s={r: statistics.median(s[phase]['route_s'][r] for s in samples)
                                           for r, _ in PAGE},
                          sqlite_connects=statistics.median(s[phase]['sqlite_connects'] for s in samples),
                          sql_statements=statistics.median(s[phase]['sql_statements'] for s in samples),
                          loads=samples[-1][phase]['loads'], loaded_rows=samples[-1][phase]['loaded_rows'],
                          status=samples[-1][phase]['status'], bytes=samples[-1][phase]['bytes'])
    out['rss_end_mb_median'] = statistics.median(s['rss_mb'] for s in samples if s['rss_mb'] is not None)
    out['peak_rss_mb_median'] = statistics.median(s['peak_rss_mb'] for s in samples)
    out['cache_entries'] = samples[-1]['cache_entries']
    return out


def env():
    return dict(python=sys.version.split()[0], platform=platform.platform(), machine=platform.machine(),
                cpus=os.cpu_count(), processor=platform.processor())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--home', required=True, help='Hermes home (root) to read; never written')
    ap.add_argument('--repo', default=str(HERE), help='checkout to benchmark (default: this one)')
    ap.add_argument('--samples', type=int, default=5)
    ap.add_argument('--soak', type=int, default=0, help='refresh cycles for the soak test (0: page benchmark)')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--json', help='write the machine-readable report here')
    ap.add_argument('--_child', choices=('page', 'trace', 'soak'), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a._child:
        out = (child_soak(a.repo, a.home, a.soak, a.seed) if a._child == 'soak'
               else child_page(a.repo, a.home, a._child == 'trace'))
        print(json.dumps(out))
        return 0

    def run(kind):
        cmd = [sys.executable, '-X', 'utf8', __file__, '--home', a.home, '--repo', a.repo, '--_child', kind,
               '--soak', str(a.soak), '--seed', str(a.seed)]
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=a.repo, check=False)
        if p.returncode:
            sys.exit(f'child failed ({kind}):\n{p.stderr[-3000:]}')
        return json.loads(p.stdout.strip().splitlines()[-1])

    report = dict(env=env(), home=Path(a.home).name, repo=a.repo, started=time.strftime('%Y-%m-%dT%H:%M:%S'))
    if a.soak:
        report['soak'] = run('soak')
        for s in report['soak']['samples']:
            print(json.dumps(s), file=sys.stderr)
    else:
        samples = [run('page') for _ in range(a.samples)]
        report.update(samples=a.samples, page=summarise(samples), raw=samples)
        tr = run('trace')
        report['tracemalloc'] = {p: dict(py_peak_mb=tr[p]['py_peak_mb'], py_current_mb=tr[p]['py_current_mb'])
                                 for p in PHASES} | {k: tr[k] for k in ('py_retained_mb', 'py_retained_idle_mb') if k in tr}
        pg = report['page']
        for ph in PHASES:
            r = pg[ph]
            print(f"{ph:5} page median {r['total_median_s']:.3f}s p95 {r['total_p95_s']:.3f}s  connects "
                  f"{r['sqlite_connects']:.0f}  sql {r['sql_statements']:.0f}  loads {r['loads']}", file=sys.stderr)
            print('      ' + '  '.join(f'{k}={v:.3f}' for k, v in r['routes_median_s'].items()), file=sys.stderr)
        print(f"rss end {pg['rss_end_mb_median']:.0f}MB peak {pg['peak_rss_mb_median']:.0f}MB  "
              f"tracemalloc {report['tracemalloc']}  caches {pg['cache_entries']}", file=sys.stderr)
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(report, indent=1, default=str), encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
