"""Context-compression quality experiment: the same task suite run under several arms, paired and order-balanced.

An arm is applied by the user's own task command, which reads its environment (TOKENSCOPE_ARM=<label> plus the arm's
`env`); TokenScope never edits Hermes config and cannot verify the setting took effect. Each arm-block is one eval run
(`evalharness.run_suite`, run id `<experiment>.<arm>.b<n>`). `report` pairs attempts by (block, task, attempt) and
reports, per task type, the quality difference and cost change against the baseline arm with seeded bootstrap
intervals. Never stored: prompts, responses, env values (key + sha256 only, as eval does).
"""

import contextlib
import datetime
import hashlib
import json
import math
import random
import re
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import evalharness as ev
from . import outcomes, sources
from .core import identifier
from .export import write_atomic

OK, CONFIG = 0, 3
SCHEMA = 'tokenscope.compress.v1'
MAX_BYTES = 1 << 20
MIN_TASKS = 10  # paired tasks per (arm, type) before any verdict ...
MIN_PAIRS = 30  # ... and paired attempts
MIN_KNOWN_SHARE = 0.8  # share of paired tasks with a known cost pair before cost counts as evidence
RESAMPLES = (100, 100000)
TOP = {'experiment', 'suite', 'arms', 'baseline', 'blocks', 'task_types', 'margin', 'cooldown_s'}
ARM = {'label', 'env', 'kind'}
KINDS = ('prune', 'summarise', 'compress', 'other')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', re.ASCII)  # no dots: run ids are <experiment>.<arm>.b<n>
LABEL = 'EXPERIMENT on this machine; paired association, not proof; weighted proxy units, not money'
CAVEATS = [
    'the arm is applied by your task command; TokenScope cannot verify the setting took effect (have the wrapper log it)',
    'cache state differs across arms (cold vs warm); use cooldown_s and order-balanced blocks, and read cost with that in mind',
    'cost is attributed by time window: run on an otherwise idle Hermes home',
    'pin the model version for the whole experiment',
]


class ExpError(ValueError):
    pass


def _dups(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ExpError(f'duplicate key {next(k for k in keys if keys.count(k) > 1)!r}')
    return dict(pairs)


def _const(name):
    raise ExpError(f'{name} is not valid in an experiment file')


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def validate(e):
    """The experiment dict (with defaults filled in) if well formed; ExpError otherwise. Unknown keys are rejected."""
    if not isinstance(e, dict) or set(e) - TOP or not {'experiment', 'suite', 'arms', 'baseline'} <= set(e):
        raise ExpError('experiment: expected keys experiment, suite, arms, baseline (+ blocks, task_types, margin, cooldown_s)')
    if not (isinstance(e['experiment'], str) and NAME.fullmatch(e['experiment'])):
        raise ExpError('experiment: expected an id of letters, digits, _ and -')
    s = e['suite']
    if not (isinstance(s, str) and s) or '\0' in s or PureWindowsPath(s).anchor or PurePosixPath(s).is_absolute() \
            or '..' in re.split(r'[\\/]', s):
        raise ExpError('suite: expected a relative path without ..')
    arms = e['arms']
    if not isinstance(arms, list) or not 2 <= len(arms) <= 6:
        raise ExpError('arms: expected 2 to 6 arms')
    seen = set()
    for a in arms:
        if not isinstance(a, dict) or set(a) - ARM or not (isinstance(a.get('label'), str) and NAME.fullmatch(a['label'])):
            raise ExpError('arm: expected {"label": id, "env": {...}?, "kind": ...?}')
        if a['label'] in seen:
            raise ExpError(f"arm {a['label']!r}: duplicate label")
        seen.add(a['label'])
        env = a.get('env', {})
        if not isinstance(env, dict) or any(not identifier(k) or not isinstance(v, str) or '\0' in v for k, v in env.items()):
            raise ExpError(f"arm {a['label']!r}: env expected {{NAME: string}} without NUL")
        if 'TOKENSCOPE_ARM' in {k.upper() for k in env}:
            raise ExpError(f"arm {a['label']!r}: TOKENSCOPE_ARM is set by TokenScope")
        if a.get('kind', 'other') not in KINDS:
            raise ExpError(f"arm {a['label']!r}: kind must be one of {', '.join(KINDS)}")
    if e['baseline'] not in seen:
        raise ExpError('baseline: must be the label of one of the arms')
    b = e.setdefault('blocks', 2 * len(arms))
    if type(b) is not int or not 1 <= b <= 50:
        raise ExpError('blocks: expected an integer 1-50')
    m = e.get('margin', 0.05)
    if not _num(m) or not 0 < m < 1:
        raise ExpError('margin: expected a number between 0 and 1')
    c = e.get('cooldown_s', 0)
    if not _num(c) or not 0 <= c <= 86400:
        raise ExpError('cooldown_s: expected a number 0-86400')
    tt = e.get('task_types', {})
    if not isinstance(tt, dict) or any(not identifier(k) or not (isinstance(v, str) and NAME.fullmatch(v)) for k, v in tt.items()):
        raise ExpError('task_types: expected {task-id: type}')
    return e


def load(path):
    """(experiment, suite, suite path, warnings, sha256 of the file). ExpError for anything wrong, before anything runs."""
    try:
        with open(path, 'rb') as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ExpError(f'larger than {MAX_BYTES} bytes')
        e = validate(json.loads(raw.decode('utf-8'), object_pairs_hook=_dups, parse_constant=_const))
        sp = (Path(path).resolve().parent / e['suite']).resolve()
        suite = ev.load_suite(sp)
    except OSError as ex:
        raise ExpError(f'{path}: cannot read ({ex.strerror or ex})') from None
    except (ValueError, RecursionError) as ex:  # ExpError, SuiteError, JSONDecodeError, UnicodeDecodeError
        raise ExpError(f'{path}: {ex}') from None
    ids = {t['id'] for t in suite['tasks']}
    extra = sorted(set(e.get('task_types', {})) - ids)
    if extra:
        raise ExpError(f'task_types names tasks not in the suite: {extra}')
    cfg = suite['config'].get('env', {})
    if any(k.upper() == 'TOKENSCOPE_ARM' for k in cfg):
        raise ExpError('the suite config.env names TOKENSCOPE_ARM, which is set by TokenScope')
    for a in e['arms']:
        merged = {**cfg, **a.get('env', {}), 'TOKENSCOPE_ARM': a['label']}
        if len({k.upper() for k in merged}) != len(merged):
            raise ExpError(f"arm {a['label']!r}: env names differ only by case from another name in the suite or arm env")
    missing = sorted(ids - set(e.get('task_types', {})))
    warns = [f"tasks without a type, grouped as 'untyped': {missing}"] if missing else []
    if e['blocks'] % len(e['arms']):
        warns.append(f"blocks ({e['blocks']}) is not a multiple of the number of arms ({len(e['arms'])}): arm order is not fully balanced")
    return e, suite, sp, warns, hashlib.sha256(raw).hexdigest()


def types_of(e, suite):
    return {t['id']: e.get('task_types', {}).get(t['id'], 'untyped') for t in suite['tasks']}


def schedule(e, gen=0):
    arms = [a['label'] for a in e['arms']]
    out = []
    for b in range(e['blocks']):
        k = b % len(arms)
        for arm in arms[k:] + arms[:k]:
            out.append(dict(block=b, arm=arm, run_id=f"{e['experiment']}.{arm}.b{b}" + (f'.r{gen}' if gen else '')))
    return out


def counts(e, suite):
    per = sum(t.get('repeats', 1) for t in suite['tasks'])
    llm = sum(t.get('repeats', 1) for t in suite['tasks'] if t.get('llm', True))
    n = e['blocks'] * len(e['arms'])
    return n * per, n * llm


# ---- files -----------------------------------------------------------------------------------------------------------

def exp_dir(home):
    return Path(home) / 'tokenscope' / 'compress'


def _path(home, name):
    if not (isinstance(name, str) and NAME.fullmatch(name)):
        raise ExpError(f'experiment id {name!r}: expected letters, digits, _ and -')
    return exp_dir(home) / f'{name}.json'


def load_manifest(home, name):
    try:
        m = json.loads(_path(home, name).read_text(encoding='utf-8'))
        ok = m['schema'] == SCHEMA and isinstance(m['schedule'], list) and isinstance(m['runs'], dict)
        ok = ok and isinstance(m['task_types'], dict) and isinstance(m['arms'], list) and _num(m['margin'])
        ok = ok and all(isinstance(s['run_id'], str) and isinstance(s['block'], int) and isinstance(s['arm'], str) for s in m['schedule'])
        if not ok:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise ExpError(f'{name}: no readable experiment manifest under {exp_dir(home)}') from None
    return m


def _save(home, m):
    p = _path(home, m['experiment'])
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(p, json.dumps(m, indent=2) + '\n', force=True)


def _used_run_ids(home):
    """Run ids that already own outcomes in the store (a run that crashed before its manifest)."""
    if not outcomes.store_path(home).is_file():
        return set()
    return {(t.get('labels') or {}).get('run') for t in outcomes.load_store(home)[0]}


def _eval_done(home, rid, sha, arm, env):
    """True when a complete eval manifest for rid exists and was produced by this suite, arm label and environment
    (`env` = {NAME: value} the child gets: config.env + arm env + TOKENSCOPE_ARM, compared by hash); False when absent;
    ExpError when unusable or different (never reported as complete)."""
    if not ev._manifest_path(home, rid).exists():
        return False
    try:
        m = ev.load_manifest(home, rid)
        got, label, msha = m['env'], m['label'], m['suite_sha256']
    except (ev.SuiteError, KeyError, TypeError):
        raise ExpError(f'{rid}: unreadable eval manifest') from None
    want = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in sorted(env.items())}
    if msha != sha or label != arm or got != want:
        raise ExpError(f'{rid}: existing eval manifest used a different suite, arm label or environment; use --restart --force')
    return True


# ---- plan / run ------------------------------------------------------------------------------------------------------

def min_pairs(margin):
    """Fewest paired attempts n for which an all-pass, zero-discordance result has Newcombe lower bound >= -margin."""
    n = MIN_PAIRS
    while 1 - outcomes.wilson(n, n)[0] > margin:
        n += 1
    return n


def plan_text(e, suite, warns):
    total, llm = counts(e, suite)
    lines = [f"tokenscope compress-experiment plan: {e['experiment']}  (baseline {e['baseline']}, margin {e.get('margin', 0.05)})"]
    lines += [f'warning: {w}' for w in warns]
    for b in range(e['blocks']):
        lines.append(f"block {b}: " + ' -> '.join(s['arm'] for s in schedule(e) if s['block'] == b))
    n = min_pairs(e.get('margin', 0.05))
    lines.append(f"to show non-inferiority at margin {e.get('margin', 0.05)} with zero discordance, a task type needs about {n} paired attempts "
                 f'per arm (at least {MIN_TASKS} tasks and {MIN_PAIRS} attempts); any discordance needs more')
    lines.append(f'{total} attempts in total, {llm} of them LLM attempts (tasks not declaring "llm": false)')
    lines.append('Running this spends model quota; `run` needs --confirm-spend when any attempt is an LLM attempt. Nothing was run.')
    return '\n'.join(lines)


def run_experiment(home, path, confirm, restart, force, show, sleep=time.sleep, log=print):
    e, suite, sp, warns, sha = load(path)
    _, llm = counts(e, suite)
    if llm and not confirm:
        raise ExpError(f'{llm} LLM attempts would spend model quota; re-run with --confirm-spend (see `plan`)')
    ssha = ev.suite_hash(suite)
    gen, old = 0, None
    with contextlib.suppress(ExpError):
        old = load_manifest(home, e['experiment'])
    if old is None and _path(home, e['experiment']).exists():
        raise ExpError(f"{e['experiment']}: unreadable experiment manifest; move it away to start over")
    if old is not None:
        gen = old.get('generation', 0)
        if restart:
            if not force:
                raise ExpError(f"{e['experiment']}: manifests exist; --restart needs --force (old eval runs are kept, new run ids)")
            gen += 1
        elif old['experiment_sha256'] != sha:
            raise ExpError('the experiment file changed since the first run; --restart --force starts a new generation')
    elif any(ev._manifest_path(home, s['run_id']).exists() for s in schedule(e)):
        if not force:
            raise ExpError(f"{e['experiment']}: eval manifests for its run ids exist without an experiment manifest; --force starts new run ids")
        used = _used_run_ids(home)
        while any(ev._manifest_path(home, s['run_id']).exists() or s['run_id'] in used for s in schedule(e, gen)):
            gen += 1
    sched = schedule(e, gen)
    for w in warns:
        log(f'warning: {w}')
    m = dict(schema=SCHEMA, experiment=e['experiment'], experiment_sha256=sha, suite_sha256=ssha, generation=gen,
             baseline=e['baseline'], margin=e.get('margin', 0.05), blocks=e['blocks'], cooldown_s=e.get('cooldown_s', 0),
             task_types=types_of(e, suite),
             arms=[dict(label=a['label'], kind=a.get('kind', 'other'),
                        env={k: hashlib.sha256(v.encode()).hexdigest() for k, v in sorted(a.get('env', {}).items())})
                   for a in e['arms']],
             schedule=sched, runs={s['run_id']: 'pending' for s in sched},
             started=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'))
    cfg = suite['config'].get('env', {})
    arm_env = {a['label']: a.get('env', {}) for a in e['arms']}
    env_of = {k: {**cfg, **v, 'TOKENSCOPE_ARM': k} for k, v in arm_env.items()}
    ran = False
    for s in sched:
        rid = s['run_id']
        if _eval_done(home, rid, ssha, s['arm'], env_of[s['arm']]):
            m['runs'][rid] = 'complete'
            log(f'skip {rid}: already complete')
            continue
        _save(home, m)
        if ran and e.get('cooldown_s', 0):
            sleep(e['cooldown_s'])
        log(f"run  {rid} (block {s['block']}, arm {s['arm']})")
        ev.run_suite(home, sp, label=s['arm'], run_id=rid, show=show, extra_env={**arm_env[s['arm']], 'TOKENSCOPE_ARM': s['arm']})
        ran = True
        m['runs'][rid] = 'complete'
    m['status'] = 'complete'
    _save(home, m)
    return m


# ---- report ----------------------------------------------------------------------------------------------------------

def _boot(units, seed, reps):
    """Seeded 95% percentile interval of sum(num)/sum(den) resampling whole tasks (units = [(num, den)])."""
    rng, vals = random.Random(seed), []
    for _ in range(reps):
        s = rng.choices(units, k=len(units))
        d = sum(u[1] for u in s)
        vals.append(sum(u[0] for u in s) / d if d else 0.0)
    vals.sort()
    return vals[int(0.025 * reps)], vals[int(0.975 * reps) - 1]


def _rate(vals):
    return round(vals, 4) if vals is not None else None


def _cell(attempts):
    n, k = len(attempts), sum(a['passed'] for a in attempts)
    known = [a for a in attempts if a['cost']['status'] == 'known']
    spent = sum(a['cost']['weighted'] for a in known)
    kpass = sum(a['passed'] for a in known)
    w = outcomes.wilson(k, n)
    return dict(attempts=n, passes=k, pass_rate=round(k / n, 4), wilson95=[round(x, 4) for x in w],
                cost_known_attempts=len(known), cost_unknown_attempts=n - len(known),
                cost_per_attempt=round(spent / len(known), 4) if known else None,
                cost_per_success=round(spent / kpass, 4) if kpass else None)


def _pairs(base, arm):
    out = {}
    for key in base.keys() & arm.keys():
        out.setdefault(key[1], []).append((base[key], arm[key]))
    return out  # task -> [(base attempt, arm attempt)]


def _newcombe_paired(a, b, c, d):
    """Newcombe (1998) method 10 95% interval for p_arm - p_base over paired attempts. a both pass, b arm only,
    c base only, d both fail. Treats attempts as independent, so it is the optimistic side of the hull."""
    n = a + b + c + d
    p1, p2 = (a + b) / n, (a + c) / n
    l1, u1 = outcomes.wilson(a + b, n)
    l2, u2 = outcomes.wilson(a + c, n)
    den = (a + b) * (c + d) * (a + c) * (b + d)
    phi = (a * d - b * c) / math.sqrt(den) if den else 0.0
    lo = (p1 - l1, u2 - p2)
    hi = (u1 - p1, p2 - l2)
    dd = p1 - p2
    return (dd - math.sqrt(max(0.0, lo[0] ** 2 + lo[1] ** 2 - 2 * phi * lo[0] * lo[1])),
            dd + math.sqrt(max(0.0, hi[0] ** 2 + hi[1] ** 2 - 2 * phi * hi[0] * hi[1])))


def _compare(pairs, margin, seed, reps, tag):
    nt, npair = len(pairs), sum(len(v) for v in pairs.values())
    both = sum(b['passed'] and a['passed'] for v in pairs.values() for b, a in v)
    neither = sum(not b['passed'] and not a['passed'] for v in pairs.values() for b, a in v)
    arm_only = sum(a['passed'] and not b['passed'] for v in pairs.values() for b, a in v)
    base_only = sum(b['passed'] and not a['passed'] for v in pairs.values() for b, a in v)
    out = dict(paired_tasks=nt, paired_attempts=npair, both_pass=both, both_fail=neither, arm_only_pass=arm_only,
               base_only_pass=base_only, quality_difference=None, interval95=None, cost_change=None, verdict='too little data')
    if not npair:  # no paired attempt at all (pairs only holds tasks with at least one pair)
        return out
    q = [(sum(a['passed'] - b['passed'] for b, a in v), len(v)) for v in pairs.values()]
    d = sum(u[0] for u in q) / npair
    blo, bhi = _boot(q, f'{seed}:{tag}:q', reps)
    nlo, nhi = _newcombe_paired(both, arm_only, base_only, neither)
    lo, hi = min(blo, nlo), max(bhi, nhi)  # hull: the wider of the task bootstrap and the paired Newcombe interval
    out.update(quality_difference=round(d, 4), interval95=[round(lo, 4), round(hi, 4)])
    known = [[(b, a) for b, a in v if b['cost']['status'] == a['cost']['status'] == 'known'] for v in pairs.values()]
    cu = [(sum(a['cost']['weighted'] - b['cost']['weighted'] for b, a in kv), len(kv)) for kv in known if kv]
    if cu:
        n = sum(u[1] for u in cu)
        bm = sum(b['cost']['weighted'] for kv in known for b, a in kv) / n
        clo, chi = _boot(cu, f'{seed}:{tag}:c', reps)
        diff = sum(u[0] for u in cu) / n
        rel = (lambda x: round(x / bm, 4)) if bm else (lambda x: None)
        out['cost_change'] = dict(known_pairs=n, total_pairs=npair, known_tasks=len(cu), total_tasks=nt,
                                  eligible=len(cu) >= MIN_TASKS and len(cu) >= MIN_KNOWN_SHARE * nt and n >= MIN_KNOWN_SHARE * npair,
                                  mean_difference=round(diff, 4), interval95=[round(clo, 4), round(chi, 4)],
                                  relative_change=rel(diff), relative_interval95=[rel(clo), rel(chi)])
    if nt >= MIN_TASKS and npair >= MIN_PAIRS:
        out['verdict'] = 'quality cost detected' if hi < 0 else 'non-inferior within margin' if lo >= -margin else 'inconclusive'
    return out


def report(home, name, resamples=2000, seed=0):
    m = load_manifest(home, name)
    by = {}  # arm -> {(block, task, attempt): attempt}
    missing, invalid = [], []
    for s in m['schedule']:
        try:
            r = ev.load_manifest(home, s['run_id'])
        except ev.SuiteError:
            missing.append(s['run_id'])
            continue
        want = next(a for a in m['arms'] if a['label'] == s['arm'])['env']
        env = r.get('env') or {}
        if (r['suite_sha256'] != m['suite_sha256'] or r['label'] != s['arm'] or not isinstance(env, dict)
                or any(env.get(k) != v for k, v in want.items())
                or env.get('TOKENSCOPE_ARM') != hashlib.sha256(s['arm'].encode()).hexdigest()):
            invalid.append(dict(run_id=s['run_id'], reason='suite hash, label or environment differs from the experiment manifest'))
            continue
        for a in r['attempts']:
            by.setdefault(s['arm'], {})[(s['block'], a['task'], a['attempt'])] = a
    types = m['task_types']
    labels = [a['label'] for a in m['arms']]
    arms, comps, tnames = {}, [], sorted(set(types.values()))
    for lab in labels:
        arms[lab] = dict(kind=next(a['kind'] for a in m['arms'] if a['label'] == lab), types={})
        for t in tnames:
            at = [a for k, a in by.get(lab, {}).items() if types.get(k[1]) == t]
            if at:
                arms[lab]['types'][t] = _cell(at)
    recs = {}
    for t in tnames:
        eligible = []
        for lab in labels:
            if lab == m['baseline']:
                continue
            base = {k: a for k, a in by.get(m['baseline'], {}).items() if types.get(k[1]) == t}
            arm = {k: a for k, a in by.get(lab, {}).items() if types.get(k[1]) == t}
            c = dict(arm=lab, task_type=t, **_compare(_pairs(base, arm), m['margin'], seed, resamples, f'{lab}:{t}'))
            cc = c['cost_change']
            c['recommended'] = (c['verdict'] == 'non-inferior within margin' and cc is not None and cc['eligible']
                                and cc['interval95'][1] < 0)
            comps.append(c)
            if c['recommended']:
                eligible.append((cc['mean_difference'], lab))
        recs[t] = dict(arm=min(eligible)[1], eligible=sorted(x[1] for x in eligible)) if eligible else None
    return dict(schema=SCHEMA, label=LABEL, experiment=m['experiment'], baseline=m['baseline'], margin=m['margin'],
                resamples=resamples, seed=seed, status=m.get('status', 'incomplete'), missing_runs=missing, invalid_runs=invalid, arms=arms,
                comparisons=comps, recommendations=recs, caveats=CAVEATS)


def _f(x, spec='.2f'):
    return 'undefined' if x is None else format(x, spec)


def render(r):
    lines = [f"tokenscope compress-experiment report: {r['experiment']} (baseline {r['baseline']}, status {r['status']})", r['label']]
    if r['missing_runs']:
        lines.append(f"missing eval runs (left out): {', '.join(r['missing_runs'])}")
    if r['invalid_runs']:
        lines.append(f"invalid eval runs (left out): {', '.join(i['run_id'] for i in r['invalid_runs'])}")
    if r['missing_runs'] or r['invalid_runs']:
        lines.append('note: the per-arm cells below include attempts that are unpaired because those runs are left out')
    for lab, a in r['arms'].items():
        for t, c in a['types'].items():
            lines.append(f"  {lab:<14}{t:<14}n={c['attempts']:<4} pass {c['pass_rate']:.2f} (95% {c['wilson95']})  "
                         f"cost/attempt {_f(c['cost_per_attempt'])} ({c['cost_unknown_attempts']} unknown)  "
                         f"cost/success {_f(c['cost_per_success'])}")
    lines.append('paired against baseline:')
    for c in r['comparisons']:
        q = 'n/a' if c['quality_difference'] is None else f"{c['quality_difference']:+.3f} (95% {c['interval95']})"
        cc = c['cost_change']
        cost = 'n/a' if cc is None else (f"{cc['mean_difference']:+.3f} (95% {cc['interval95']}, known cost for "
                                         f"{cc['known_pairs']}/{cc['total_pairs']} pairs, {cc['known_tasks']}/{cc['total_tasks']} tasks)")
        lines.append(f"  {c['arm']} / {c['task_type']}: {c['verdict'].upper()}  tasks {c['paired_tasks']}, discordant "
                     f"{c['arm_only_pass']} arm-only / {c['base_only_pass']} base-only; quality {q}; cost {cost}")
    for t, rec in r['recommendations'].items():
        lines.append(f"recommendation for {t}: " + (f"{rec['arm']} (non-inferior, cost down; eligible {rec['eligible']})" if rec
                                                    else f'no recommendation for {t}'))
    lines += ['caveats:', *(f'  - {c}' for c in r['caveats'])]
    return '\n'.join(lines)


# ---- CLI -------------------------------------------------------------------------------------------------------------

def _err(msg):
    print(f'tokenscope compress-experiment: {msg}', file=sys.stderr)
    return CONFIG


def list_experiments(home):
    out = []
    for p in sorted(exp_dir(home).glob('*.json')):
        try:
            m = load_manifest(home, p.stem)
        except ExpError:
            continue
        done = sum(v == 'complete' for v in m['runs'].values())
        out.append(dict(experiment=m['experiment'], status=m.get('status', 'incomplete'), runs_complete=done,
                        runs_total=len(m['runs']), started=m.get('started')))
    return out


def _guard(fn, *a):
    """fn(*a); content of a manifest that passed load but is malformed becomes ExpError (exit 3). Used only on read paths."""
    try:
        return fn(*a)
    except (KeyError, TypeError, AttributeError, StopIteration, IndexError):
        raise ExpError('malformed experiment or eval manifest') from None


def run(args):
    home = sources.hermes_home(args.home)
    try:
        if args.compress == 'list':
            rows = _guard(list_experiments, home)
            print(json.dumps(rows, indent=2) if args.json else '\n'.join(
                [f"{'experiment':<24}{'status':<12}{'runs':<9}started",
                 *(f"{r['experiment']:<24}{r['status']:<12}{r['runs_complete']}/{r['runs_total']:<7}{r['started']}" for r in rows)]
                if rows else ['no compress experiments']))
            return OK
        if args.compress == 'plan':
            e, suite, _, warns, _ = load(args.file)
            total, llm = counts(e, suite)
            if args.json:
                print(json.dumps(dict(schema=SCHEMA, experiment=e['experiment'], schedule=schedule(e), attempts=total,
                                      llm_attempts=llm, warnings=warns, spends_quota=bool(llm)), indent=2))
            else:
                print(plan_text(e, suite, warns))
            return OK
        if args.compress == 'run':
            m = run_experiment(home, args.file, args.confirm_spend, args.restart, args.force, args.show_output)
            print(f"{m['experiment']}: {sum(v == 'complete' for v in m['runs'].values())}/{len(m['runs'])} arm-blocks complete; "
                  f"manifest {_path(home, m['experiment'])}")
            return OK
        if not RESAMPLES[0] <= args.resamples <= RESAMPLES[1]:
            return _err(f'--resamples: expected {RESAMPLES[0]} to {RESAMPLES[1]}')
        r = _guard(report, home, args.experiment, args.resamples, args.seed)
        print(json.dumps(r, indent=2) if args.json else _guard(render, r))
        return OK
    except (ExpError, ev.SuiteError, ValueError, FileExistsError) as ex:
        return _err(str(ex) if not isinstance(ex, FileExistsError) else f'{ex} already exists (outcomes or manifest)')
    except OSError as ex:
        return _err(f'{type(ex).__name__}: {ex}')
