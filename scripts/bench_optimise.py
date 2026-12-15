"""`tokenscope optimise` benchmark: snapshot loading and rule execution are timed SEPARATELY, per fresh process.

    python scripts/bench_optimise.py --make sparse|malformed --src DEMO_HOME --out NEW_HOME
    python scripts/bench_optimise.py --home DIR --days N --now EPOCH --repo A --repo B [--samples 5] [--json out.json]

Each sample runs every --repo checkout (e.g. a worktree of the pre-change commit and this branch) in its own
interpreter, interleaved (A B A B ...) so drift hits both equally. Per sample:

  load_s    Snapshot(home, ...): ledger + state.db + tool-result scan + derived fields (the one read)
  rules_s   the sum of every rule in optimise.RULES run on that snapshot (no grouping, no ranking)
  build_s   optimise.build(snap=...): rules + overlap marking, grouping, ranking, coverage, capabilities
  peak_mb   process peak working set after build (Windows PeakWorkingSetSize / POSIX ru_maxrss); import_mb is the
            figure before any work, so (peak_mb - import_mb) is what the run itself needed
  connects  sqlite3.connect calls made while the rules ran (a rule that scans a ledger itself would show here)

Nothing is written next to the data and no row content is printed. Not a CI gate: wall-clock numbers are noisy.
"""
import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def peak_mb():
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ('PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage',
                                               'QuotaPeakNonPagedPoolUsage', 'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        c = PMC()
        c.cb = ctypes.sizeof(c)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.PeakWorkingSetSize / 1048576
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / (1048576 if sys.platform == 'darwin' else 1024)


def child(a):
    sys.path.insert(0, a.repo)
    import sqlite3
    from tokenscope import optimise as op
    out = dict(repo=a.repo, import_mb=round(peak_mb(), 1))
    try:
        t = time.perf_counter()
        s = op.Snapshot(a.home, days=a.days, now=a.now)
        out['load_s'] = round(time.perf_counter() - t, 4)
        out['rows'], out['all_rows'], out['results'] = len(s.rows), len(s.all_rows), len(s.results)
        out['peak_after_load_mb'] = round(peak_mb(), 1)
        n, real = [0], sqlite3.connect
        sqlite3.connect = lambda *x, **k: n.__setitem__(0, n[0] + 1) or real(*x, **k)
        per, errs = {}, 0
        t = time.perf_counter()
        for rule in op.RULES:
            t1 = time.perf_counter()
            try:
                rule(s)
            except Exception:  # noqa: BLE001 - timing only
                errs += 1
            per[rule.__name__.split('_')[0]] = round(time.perf_counter() - t1, 4)
        out['rules_s'], out['rule_errors'] = round(time.perf_counter() - t, 4), errs
        t = time.perf_counter()
        d = op.build(None, snap=s, days=a.days, now=a.now)
        out['build_s'] = round(time.perf_counter() - t, 4)
        sqlite3.connect = real
        out.update(connects_during_rules_and_build=n[0], per_rule_s=per, findings=len(d['findings']), groups=len(d.get('groups') or []),
                   rule_errors_in_build=len(d['rule_errors']), json_bytes=len(json.dumps(d)))
    except Exception as e:  # noqa: BLE001 - a crash is a result
        out['error'] = f'{type(e).__name__}: {str(e)[:120]}'
    out['peak_mb'] = round(peak_mb(), 1)
    print(json.dumps(out))


def make(a):
    """Derive a sparse or malformed home from a demo home (`tokenscope demo`): see docs/perf-results/rec-intel/."""
    import glob
    import shutil
    import sqlite3
    shutil.copytree(a.src, a.out)
    ledgers = glob.glob(os.path.join(a.out, '**', 'ledger.sqlite3'), recursive=True)
    for f in ledgers:
        c = sqlite3.connect(f)
        if a.make == 'sparse':  # ~1 call in 40, nothing else: long window, little data, no state.db
            c.execute("DELETE FROM requests WHERE rowid % 40 != 0")
        else:  # unknown usage, missing ids/model/end time on a share of rows (both engines must survive these)
            c.execute("UPDATE requests SET input_tokens = NULL, output_tokens = NULL WHERE rowid % 10 = 1")
            c.execute("UPDATE requests SET session_id = NULL WHERE rowid % 20 = 2")
            c.execute("UPDATE requests SET model = NULL WHERE rowid % 20 = 3")
            c.execute("UPDATE requests SET ended_at = NULL WHERE rowid % 20 = 4")
            c.execute("UPDATE requests SET cached_input_tokens = NULL, cache_write_tokens = NULL WHERE rowid % 20 = 5")
        c.commit()
        c.execute('VACUUM')
        c.close()
    if a.make == 'sparse':
        os.remove(os.path.join(a.out, 'state.db'))
    else:
        for name in ('limits.json', 'anomalies.json', 'alert-settings.json'):
            with open(os.path.join(a.out, 'tokenscope', name), 'w', encoding='utf-8') as f:
                f.write('{"bad json')
        with open(os.path.join(a.out, 'state.db'), 'wb') as f:
            f.write(b'SQLite format 3\x00' + b'\x00' * 40)  # truncated database
    print(f'{a.make}: {len(ledgers)} ledgers in {a.out}')


def med(xs):
    return round(statistics.median(xs), 4) if xs else None


def spread(xs):
    return [round(min(xs), 4), round(max(xs), 4)] if xs else None


def parent(a):
    runs = {r: [] for r in a.repo}
    for i in range(a.samples):
        for r in (a.repo if i % 2 == 0 else a.repo[::-1]):  # alternate who goes first
            p = subprocess.run([sys.executable, os.path.abspath(__file__), '--child', '--repo', r, '--home', a.home, '--days', str(a.days),
                                '--now', str(a.now)], capture_output=True, text=True, timeout=1800)
            try:
                runs[r].append(json.loads(p.stdout.strip().splitlines()[-1]))
            except (ValueError, IndexError):
                runs[r].append(dict(error=f'child failed: {p.stderr.strip()[-200:]}'))
    res = dict(home=os.path.basename(a.home.rstrip('/\\')), days=a.days, samples=a.samples, python=platform.python_version(),
               platform=platform.platform(), cpu_count=os.cpu_count(), engines={})
    for r, rs in runs.items():
        ok = [x for x in rs if 'error' not in x]
        e = dict(repo=r, ok=len(ok), errors=sorted({x['error'] for x in rs if 'error' in x}), raw=rs)
        for k in ('load_s', 'rules_s', 'build_s', 'peak_mb', 'import_mb', 'peak_after_load_mb'):
            e[k] = dict(median=med([x[k] for x in ok if k in x]), range=spread([x[k] for x in ok if k in x]))
        if ok:
            e.update({k: ok[0].get(k) for k in ('rows', 'all_rows', 'results', 'findings', 'groups', 'connects_during_rules_and_build')})
        res['engines'][r] = e
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(res, f, indent=1)
    print(json.dumps({r: {k: e[k] for k in ('ok', 'errors', 'load_s', 'rules_s', 'build_s', 'peak_mb', 'rows') if k in e}
                      for r, e in res['engines'].items()}, indent=1))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--home')
    ap.add_argument('--make', choices=('sparse', 'malformed'))
    ap.add_argument('--src')
    ap.add_argument('--out')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--now', type=float, help='end of the window (the demo\'s --now)')
    ap.add_argument('--repo', action='append')
    ap.add_argument('--samples', type=int, default=5)
    ap.add_argument('--json')
    ap.add_argument('--child', action='store_true')
    args = ap.parse_args()
    if args.make:
        make(args)
    elif args.child:
        args.repo = args.repo[0]
        child(args)
    else:
        parent(args)
