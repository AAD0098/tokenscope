"""Regression eval harness: run a task suite against one configuration, then compare two runs.

`run` executes each attempt as a child process (no shell, stdout/stderr discarded unless --show-output), records pass/fail
in the outcome store (kind 'eval') and writes a manifest of ids, hashes, exit codes and times. Never stored: prompts,
responses, child output, env values (key + sha256 only). Cost per attempt is the ledger rows whose started_at lies in the
attempt's window: no rows, or a row without reported usage, is unknown (None), never 0, unless the task declares
"llm": false. Concurrent Hermes activity in the same home is attributed to the attempt. `compare` reports a measured
difference on this machine, association not proof; weighted units are a proxy, not billing.
"""

import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from statistics import median

from . import anomalies, attrib, experiment, latency, outcomes, sources
from .core import identifier
from .diagnose import DEFAULT_WEIGHTS, LABEL, usage_known
from .export import write_atomic

OK, REGRESSION, CONFIG, INCONCLUSIVE = 0, 1, 3, 4
MIN_N = 10  # attempts (or samples) per side before any verdict; below it the metric is inconclusive
MAX_UNKNOWN = 0.2  # share of attempts with unknown cost above which cost is inconclusive
PASS_THRESHOLD = 0.10  # absolute pass-rate drop that counts as material
TOP = {'suite', 'config', 'tasks'}
TASK = {'id', 'cmd', 'check', 'cwd', 'timeout_s', 'repeats', 'llm'}
RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@+-]{0,127}', re.ASCII)  # a file name: no separators, ':' or leading '.'
NOTE = 'measured difference on this machine, association not proof; weighted units are a proxy, not billing'


class SuiteError(ValueError):
    pass


def _argv(v, name):
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
        raise SuiteError(f'{name}: expected a non-empty list of non-empty strings')
    if any('\0' in x for x in v):
        raise SuiteError(f'{name}: NUL character in argv')
    return v


def _task(t, seen):
    if not isinstance(t, dict) or set(t) - TASK:
        raise SuiteError(f'task: unknown keys {sorted(set(t) - TASK) if isinstance(t, dict) else t!r}')
    if not identifier(t.get('id')) or t['id'] in seen:
        raise SuiteError(f"task id {t.get('id')!r}: expected a unique identifier")
    seen.add(t['id'])
    _argv(t.get('cmd'), f"{t['id']}.cmd")
    if 'check' in t:
        _argv(t['check'], f"{t['id']}.check")
    if 'cwd' in t:
        c = t['cwd']
        if not (isinstance(c, str) and c) or '\0' in c or PureWindowsPath(c).anchor or PurePosixPath(c).is_absolute() \
                or '..' in re.split(r'[\\/]', c):
            raise SuiteError(f"{t['id']}.cwd: expected a relative path inside the suite directory")
    s = t.get('timeout_s', 600)
    if isinstance(s, bool) or not isinstance(s, (int, float)) or not math.isfinite(s) or s <= 0:
        raise SuiteError(f"{t['id']}.timeout_s: expected a number > 0")
    r = t.get('repeats', 1)
    if type(r) is not int or r < 1:
        raise SuiteError(f"{t['id']}.repeats: expected an integer >= 1")
    if not isinstance(t.get('llm', True), bool):
        raise SuiteError(f"{t['id']}.llm: expected true or false")


NO_INHERIT, child_env = outcomes.NO_INHERIT, outcomes.child_env  # approval-bypass filter (catalog rule 12)


def validate(s):
    """The suite dict if it is well formed; SuiteError otherwise. Unknown keys are rejected at every level."""
    if not isinstance(s, dict) or set(s) - TOP or not TOP <= set(s):
        raise SuiteError('suite: expected exactly the keys suite, config, tasks')
    if not identifier(s['suite']):
        raise SuiteError('suite: name must be an identifier')
    c = s['config']
    if not isinstance(c, dict) or set(c) - {'label', 'env'} or not identifier(c.get('label')):
        raise SuiteError('config: expected {"label": identifier, "env": {...}?}')
    env = c.get('env', {})
    if not isinstance(env, dict) or any(not identifier(k) or not isinstance(v, str) for k, v in env.items()):
        raise SuiteError('config.env: expected {NAME: string}')
    if any('\0' in v for v in env.values()) or len({k.upper() for k in env}) != len(env):
        raise SuiteError('config.env: NUL in a value, or names that differ only by case')
    if any(k.upper() in NO_INHERIT for k in env):
        raise SuiteError('config.env: HERMES_YOLO_MODE cannot be set by a suite (it would skip Hermes approvals)')
    if not isinstance(s['tasks'], list) or not s['tasks']:
        raise SuiteError('tasks: expected a non-empty list')
    seen = set()
    for t in s['tasks']:
        _task(t, seen)
    return s


def suite_hash(s):
    """sha256 of the canonical suite minus `config`: two runs differing only in configuration share it."""
    body = json.dumps({k: v for k, v in s.items() if k != 'config'}, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(body.encode()).hexdigest()


def load_suite(path):
    try:
        return validate(json.loads(Path(path).read_text(encoding='utf-8')))
    except (OSError, ValueError) as e:  # SuiteError and JSONDecodeError are ValueErrors
        raise SuiteError(f'{path}: {e}') from None


# ---- running ---------------------------------------------------------------------------------------------------------

def _kill(proc):
    """Best effort: the child and its descendants (own process group on POSIX, taskkill /T on Windows)."""
    try:
        if os.name == 'posix':
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass
    proc.kill()


def _exec(argv, cwd, env, timeout, show):
    """(exit code or None, reason or None): reason is 'timeout' or 'cannot_run' when no exit code exists."""
    out = None if show else subprocess.DEVNULL
    group = dict(start_new_session=True) if os.name == 'posix' else dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=out, stdin=subprocess.DEVNULL, **group)
    except OSError:
        return None, 'cannot_run'
    try:
        return proc.wait(timeout), None
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.wait()
        return None, 'timeout'
    except BaseException:  # Ctrl-C: do not leave the attempt running
        _kill(proc)
        with contextlib.suppress(BaseException):
            proc.wait(5)  # reap it (no zombie on POSIX); never block the interrupt for long
        raise


def attempt(task, base, env, show):
    """Run cmd, then check only if cmd exited 0. Pass = check (or, without one, cmd) exited 0."""
    cwd, t = str((base / task['cwd']).resolve()) if 'cwd' in task else str(base), task.get('timeout_s', 600)
    start = time.time()
    code, why = _exec(task['cmd'], cwd, env, t, show)
    check = None
    if why is None and code == 0 and 'check' in task:
        check, why = _exec(task['check'], cwd, env, t, show)
        passed = why is None and check == 0
        why = why or (None if passed else 'check_failed')
    else:
        passed = why is None and code == 0
        why = why or (None if passed else 'cmd_failed')
    return dict(task=task['id'], passed=passed, reason=why or 'passed', started_at=start, ended_at=time.time(),
                exit_code=code, check_exit_code=check)


def _tokens(rows):
    return dict(input_tokens=sum(r['input_tokens'] for r in rows), output_tokens=sum(r['output_tokens'] for r in rows),
                cache_read_tokens=sum(r.get('cached_input_tokens') or 0 for r in rows),
                cache_write_tokens=sum(r.get('cache_write_tokens') or 0 for r in rows))


def window_cost(a, rows, failed, meta, mult, llm=True):
    """Cost block of one attempt from ledger `rows` (successful) with a.started_at <= started_at <= a.ended_at.
    status 'known' with weighted units, or 'unknown' with a reason and weighted None. llm=False declares zero."""
    lo, hi = a['started_at'], a['ended_at']
    inw = [r for r in rows if lo <= r['started_at'] <= hi]
    block = dict(calls=len(inw), failed_calls=sum(lo <= r['started_at'] <= hi for r in failed), ttfc_s=[])
    if not llm:
        return dict(block, status='known', reason='declared no llm', weighted=0.0, unknown_calls=0, input_tokens=0,
                    output_tokens=0, cache_read_tokens=0, cache_write_tokens=0)
    unknown = [r for r in inw if not usage_known(r)]
    blank = dict(weighted=None, input_tokens=None, output_tokens=None, cache_read_tokens=None, cache_write_tokens=None)
    if not inw:
        return dict(block, status='unknown', reason='no ledger rows in the window', unknown_calls=0, **blank)
    if unknown:
        return dict(block, status='unknown', reason='usage not reported', unknown_calls=len(unknown), **blank)
    ws = [attrib.weighted_or_none(r, DEFAULT_WEIGHTS, mult, meta) for r in inw]
    if None in ws:
        return dict(block, status='unknown', reason='weight unknown', unknown_calls=ws.count(None), **blank)
    w = sum(ws)
    return dict(block, status='known', reason='ledger rows', weighted=round(w, 3), unknown_calls=0, **_tokens(inw))


def _first_chunks(lat, lo, hi):
    out = []
    for r in lat:
        if r.get('outcome') == 'success' and lo <= r['started_at'] <= hi:
            status, ttfc, _ = latency.classify(r)
            if status in ('ok', 'retried') and ttfc is not None:
                out.append(round(ttfc, 4))
    return out


def attach_costs(home, attempts, llm_of, since):
    """Fill attempts[i]['cost'] from the ledgers of every profile (loaded once, read-only)."""
    rows = sources.load_requests(home, since=since)
    lat = sources.load_latency_rows(home, since=since)
    failed = [r for r in lat if r.get('outcome') != 'success']
    meta, mult = sources.load_sessions(home), sources.load_config(home).get('multipliers') or {}
    for a in attempts:
        a['cost'] = window_cost(a, rows, failed, meta, mult, llm_of[a['task']])
        a['cost']['ttfc_s'] = _first_chunks(lat, a['started_at'], a['ended_at'])


def _utc(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def eval_dir(home):
    return Path(home) / 'tokenscope' / 'eval'


def _manifest_path(home, run_id):
    """<eval dir>/<run_id>.json; ValueError unless run_id is a plain file name that stays in the eval dir."""
    if not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id) and '..' not in run_id
            and not run_id.lower().endswith('.json') and identifier(run_id)):  # '.json' would be read as a path
        raise ValueError(f'run id {run_id!r}: expected letters, digits and _.@+- (no separators, no leading dot)')
    path = (eval_dir(home) / f'{run_id}.json').resolve()
    if path.parent != eval_dir(home).resolve():
        raise ValueError(f'run id {run_id!r} escapes the eval directory')
    return path


def run_suite(home, suite_path, label=None, run_id=None, show=False, extra_env=None):
    """Run every attempt sequentially, record outcomes, write and return the manifest. SuiteError/ValueError/
    FileExistsError for bad input (before anything runs); OSError when the store cannot be written.
    `extra_env` ({NAME: str}, e.g. a compression arm) is merged over config.env and hashed into the manifest the same way."""
    suite = load_suite(suite_path)
    label = label or suite['config']['label']
    run_id = run_id or f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    if not identifier(label):
        raise ValueError('label must be an identifier')
    path = _manifest_path(home, run_id)
    if path.exists():
        raise FileExistsError(run_id)
    # A reused id would fail at the first record, after an attempt was wasted; a corrupt store fails here (exit 3),
    # before any attempt runs. Attempts of run 'r1.x' carry label run=r1.x, so they do not block run 'r1'.
    tasks = outcomes.load_store(home)[0] if outcomes.store_path(home).is_file() else []
    if any(t['id'].startswith(f'{run_id}.') and (t.get('labels') or {}).get('run', run_id) == run_id for t in tasks):
        raise FileExistsError(run_id)
    extra_env = extra_env or {}
    cfg_env = {**suite['config'].get('env', {}), **extra_env}
    if any(not identifier(k) or not isinstance(v, str) or '\0' in v for k, v in extra_env.items()) \
            or len({k.upper() for k in cfg_env}) != len(cfg_env):
        raise SuiteError('extra env: expected {NAME: string} without NUL, and no names that differ only by case from config.env')
    if any(k.upper() in NO_INHERIT for k in extra_env):
        raise SuiteError('extra env: HERMES_YOLO_MODE cannot be set (it would skip Hermes approvals)')
    env = {**child_env(), **cfg_env}
    base, started, attempts, n = Path(suite_path).resolve().parent, time.time(), [], {}
    for task in suite['tasks']:
        for _ in range(task.get('repeats', 1)):
            n[task['id']] = n.get(task['id'], 0) + 1
            a = attempt(task, base, env, show)
            a['attempt'] = n[task['id']]
            attempts.append(a)
            outcomes.record_outcome(home, f"{run_id}.{a['task']}.{a['attempt']}", a['passed'], kind='eval', start=a['started_at'],
                                    end=a['ended_at'], labels=dict(suite=suite['suite'], run=run_id, task=a['task'],
                                                                  attempt=str(a['attempt']), config=label))
    ended = time.time()
    attach_costs(home, attempts, {t['id']: t.get('llm', True) for t in suite['tasks']}, started)
    m = dict(version=1, run_id=run_id, suite=suite['suite'], suite_sha256=suite_hash(suite), label=label,
             env={k: hashlib.sha256(v.encode()).hexdigest() for k, v in sorted(cfg_env.items())},
             started_at=started, ended_at=ended, started=_utc(started), ended=_utc(ended), attempts=attempts)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(path, json.dumps(m, indent=2) + '\n')
    return m


# ---- comparing -------------------------------------------------------------------------------------------------------

def load_manifest(home, ref):
    """Manifest from a path or a run id under <home>/tokenscope/eval. SuiteError when missing or malformed."""
    try:
        is_path = any(c in ref for c in '/\\') or ref.endswith('.json')
        p = Path(ref) if is_path else _manifest_path(home, ref)
        m = json.loads(p.read_text(encoding='utf-8'))
        _check_manifest(m)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SuiteError(f'{ref}: not a readable eval manifest ({type(e).__name__})') from None
    return m


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _check_manifest(m):
    """ValueError unless every field compare and list read has the right type."""
    ok = m['version'] == 1 and all(isinstance(m[k], str) for k in ('run_id', 'label', 'suite', 'suite_sha256', 'started'))
    ok = ok and _num(m['started_at']) and isinstance(m['attempts'], list) and m['attempts']
    for a in m['attempts'] if ok else ():
        c = a['cost']
        ok = ok and isinstance(a['task'], str) and isinstance(a['passed'], bool) and _num(a['started_at']) and _num(a['ended_at'])
        ok = ok and isinstance(c, dict) and c['status'] in ('known', 'unknown') and isinstance(c['ttfc_s'], list) and all(map(_num, c['ttfc_s']))
        ok = ok and (c['status'] != 'known' or _num(c['weighted']))
    if not ok:
        raise ValueError('malformed manifest')


def _verdict(lo, hi, point, thr, n, bad_when_up):
    """regression | improvement | no detectable change | inconclusive for a difference with interval (lo, hi).
    Material = |point| >= thr. Interval excludes 0 and material -> regression/improvement; material but the interval
    spans 0 or too few samples -> inconclusive; otherwise no detectable change
    (which includes a change below the threshold)."""
    if n < MIN_N:
        return 'inconclusive'
    up, down = lo > 0, hi < 0
    if (up or down) and abs(point) >= thr:
        return 'regression' if up == bad_when_up else 'improvement'
    if abs(point) >= thr and not (up or down):
        return 'inconclusive'
    return 'no detectable change'


def pass_rate(base, head):
    kb, kh = sum(a['passed'] for a in base), sum(a['passed'] for a in head)
    nb, nh = len(base), len(head)
    lo, hi = anomalies.newcombe(kh, nh, kb, nb)
    d = kh / nh - kb / nb
    return dict(metric='pass_rate', base=kb / nb, head=kh / nh, base_n=nb, head_n=nh, difference=round(d, 4),
                interval95=[round(lo, 4), round(hi, 4)], verdict=_verdict(lo, hi, d, PASS_THRESHOLD, min(nb, nh), False))


def _mean_diff(xs_base, xs_head, unknown=(0, 0)):
    """Bootstrap (experiment.bootstrap, 90%) of the mean difference head - base as a share of the base mean."""
    nb, nh = len(xs_base), len(xs_head)
    out = dict(base_n=nb, head_n=nh, unknown_excluded=list(unknown), base_median=_med(xs_base), head_median=_med(xs_head))
    if min(nb, nh) < MIN_N or (unknown[0] / (nb + unknown[0]) > MAX_UNKNOWN or unknown[1] / (nh + unknown[1]) > MAX_UNKNOWN):
        return dict(out, verdict='inconclusive', relative_change=None, interval90=None)
    sb, sh = [(x, 1) for x in xs_base], [(x, 1) for x in xs_head]
    mb = sum(xs_base) / nb
    if mb == 0:
        return dict(out, verdict='no detectable change' if not any(xs_head) else 'inconclusive', relative_change=None, interval90=None)
    diff, lo, hi = experiment.bootstrap(sb, sh)
    r = lambda v: round(v / mb, 4)
    return dict(out, verdict=_verdict(lo, hi, diff / mb, experiment.THRESHOLD, min(nb, nh), True),
                relative_change=r(diff), interval90=[r(lo), r(hi)])


def _med(xs):
    return round(median(xs), 4) if xs else None


def _known(attempts):
    return [a['cost']['weighted'] for a in attempts if a['cost']['status'] == 'known']


def compare_runs(base, head):
    """Per-metric verdicts for HEAD against BASE, plus the overall exit code (0, or 1 when any metric regressed; --strict's 4 is applied by the CLI)."""
    ab, ah = base['attempts'], head['attempts']
    metrics = {'pass_rate': pass_rate(ab, ah)}
    ub, uh = (sum(a['cost']['status'] != 'known' for a in x) for x in (ab, ah))
    metrics['cost_per_attempt'] = dict(unit='weighted units (proxy)', **_mean_diff(_known(ab), _known(ah), unknown=(ub, uh)))
    metrics['wall_time_s'] = _mean_diff([a['ended_at'] - a['started_at'] for a in ab], [a['ended_at'] - a['started_at'] for a in ah])
    tb, th = ([t for a in x for t in a['cost'].get('ttfc_s') or ()] for x in (ab, ah))
    metrics['ttfc_s'] = _mean_diff(tb, th) if tb or th else dict(verdict='not measured', base_n=0, head_n=0)
    tasks = {}
    for t in sorted({a['task'] for a in ab} & {a['task'] for a in ah}):
        tasks[t] = pass_rate([a for a in ab if a['task'] == t], [a for a in ah if a['task'] == t])
    verdicts = [m['verdict'] for m in metrics.values()]
    code = REGRESSION if 'regression' in verdicts else OK
    return dict(note=NOTE, label=LABEL, base=_ident(base), head=_ident(head), metrics=metrics, tasks=tasks,
                regressed_tasks=[t for t, m in tasks.items() if m['verdict'] == 'regression'],
                any_inconclusive='inconclusive' in verdicts), code


def _ident(m):
    return dict(run_id=m['run_id'], label=m['label'], attempts=len(m['attempts']), suite_sha256=m['suite_sha256'][:12])


def render(r):
    lines = [f"tokenscope eval compare: {r['base']['label']} ({r['base']['run_id']}) -> {r['head']['label']} ({r['head']['run_id']})",
             r['note']]
    for name, m in r['metrics'].items():
        extra = ''
        if 'difference' in m:
            extra = f"  {m['base']:.2f} -> {m['head']:.2f}, difference {m['difference']:+.2f} (95% {m['interval95']})"
        elif m.get('relative_change') is not None:
            extra = f"  median {m['base_median']} -> {m['head_median']}, mean change {m['relative_change']:+.1%} (90% {m['interval90']})"
        elif m.get('base_n') or m.get('head_n'):
            extra = f"  n {m['base_n']}/{m['head_n']}, unknown excluded {m.get('unknown_excluded', '-')}"
        lines.append(f"{name:<18}{m['verdict'].upper()}{extra}")
    for t, m in r['tasks'].items():
        lines.append(f"  task {t}: {m['verdict']} ({m['base_n']}/{m['head_n']} attempts)")
    return '\n'.join(lines)


# ---- CLI -------------------------------------------------------------------------------------------------------------

def _err(msg):
    print(f'tokenscope eval: {msg}', file=sys.stderr)
    return CONFIG


def list_runs(home):
    out = []
    for p in sorted(eval_dir(home).glob('*.json')):
        try:
            m = load_manifest(home, str(p))
        except (SuiteError, ValueError, KeyError, TypeError):
            continue
        out.append(dict(run_id=m['run_id'], suite=m['suite'], label=m['label'], attempts=len(m['attempts']),
                        passed=sum(a['passed'] for a in m['attempts']), started=m['started'], started_at=m['started_at']))
    return sorted(out, key=lambda r: r['started_at'])


def run(args):
    home = sources.hermes_home(args.home)
    try:
        if args.eval == 'run':
            m = run_suite(home, args.suite, args.label, args.run_id, args.show_output)
            done = dict(run_id=m['run_id'], suite=m['suite'], label=m['label'], attempts=len(m['attempts']),
                        passed=sum(a['passed'] for a in m['attempts']), manifest=str(eval_dir(home) / f"{m['run_id']}.json"))
            print(json.dumps(done, indent=2) if args.json else
                  f"{done['run_id']}: {done['passed']}/{done['attempts']} attempts passed ({done['label']}); manifest {done['manifest']}")
            return OK
        if args.eval == 'list':
            rows = list_runs(home)
            head = f"{'run':<28}{'suite':<16}{'label':<16}{'passed':<9}started"
            body = [f"{r['run_id']:<28}{r['suite']:<16}{r['label']:<16}{r['passed']}/{r['attempts']:<7}{r['started']}" for r in rows]
            print(json.dumps(rows, indent=2) if args.json else '\n'.join([head, *body] if rows else ['no eval runs']))
            return OK
        base, head = load_manifest(home, args.base), load_manifest(home, args.head)
        if base['suite_sha256'] != head['suite_sha256'] and not args.allow_suite_change:
            return _err('the two runs used different suites (hash differs); pass --allow-suite-change to compare anyway')
    except (SuiteError, ValueError) as e:
        return _err(str(e))
    except FileExistsError as e:
        return _err(f'{e} already exists')
    except OSError as e:
        return _err(f'{type(e).__name__}: {e}')
    try:
        r, code = compare_runs(base, head)
    except (ValueError, KeyError, TypeError) as e:
        return _err(f'cannot compare: {type(e).__name__}')
    r['suite_changed'] = base['suite_sha256'] != head['suite_sha256']
    if code == OK and args.strict and r['any_inconclusive']:
        code = INCONCLUSIVE
    r['exit_code'] = code
    print(json.dumps(r, indent=2) if args.json else render(r) + f'\nexit {code}')
    return code
