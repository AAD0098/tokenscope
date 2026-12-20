"""Experiment tracking: record a lever change, then compare BEFORE vs AFTER ledger windows. Association, not proof.

Read-only on Hermes data and config: the human applies the config change; this module only records it and reads
config.yaml (values of five lever keys) to snapshot it. State lives in one user-writable JSON file, written atomically.
Stdlib only, no model calls, session ids appear as sid8 only. Proxy, not billing.
"""

import datetime
import json
import math
import os
import random
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

from . import compress, outcomes, sources
from .attrib import _weighted
from .diagnose import DEFAULT_WEIGHTS, _multiplier

LEVER_KEYS = ('threshold_tokens', 'proactive_prune_tokens', 'idle_compact_after_seconds', 'target_ratio', 'protect_last_n')
STORE = Path.home() / 'Documents' / 'TokenScope-Reports' / 'experiments.json'
BASELINE_DAYS, BOOT, SEED, CAP, IDLE_GAP, REBUILD_MIN = 14, 2000, 20260101, 160_000, 3600, 30_000
MIN_SESSIONS, MIN_SESSIONS_DAYS, MIN_DAYS, THRESHOLD, MIX_FLAG = 30, 10, 3, 0.10, 15.0
NOTE = 'association, not proof; proxy, not billing'
# Quality guard, declared before looking: >= QUALITY_MIN joined outcomes each side; 'held' when the 90% Newcombe interval
# of (after - before) pass rate rules out a drop larger than QUALITY_MARGIN, 'regressed' when it lies entirely below 0.
QUALITY_MIN, QUALITY_MARGIN, Z90, QUALITY_LOAD_MARGIN = 10, 0.10, 1.6449, 2 * 86400


# ---- store -----------------------------------------------------------------------------------------------------------

def load(path):
    """[] only when the store does not exist yet; an unreadable or corrupt store raises ValueError (never overwritten)."""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f'cannot read {path}: {error}') from None
    try:
        data = json.loads(text)
    except ValueError as error:
        raise ValueError(f'{path} is corrupt ({error}); fix or move it, nothing was written') from None
    if not isinstance(data, dict) or not isinstance(data.get('experiments'), list):
        raise ValueError(f'{path} has no experiments list; fix or move it, nothing was written')
    return data['experiments']


def save(path, exps):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + '.bak'))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'experiments': exps}, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_time(text, now):
    if text == 'now':
        return now
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f'--from must be ISO-8601 or "now", got {text!r}') from None
    return dt.timestamp()  # naive = local time


UNREADABLE = 'unreadable'
SECTIONS = {'compression', 'idle'}  # a lever key only counts under one of these ancestors (by indentation)


def config_snapshot(profile_dir):
    """{leaf key: number | None | 'unreadable'} read from <profile_dir>/config.yaml (values only, nothing written).
    None = not set (no file, absent, commented out, wrong section or non-numeric): the Hermes default applies.
    'unreadable' = the file exists but cannot be read. Tiny indentation-aware scan: the first numeric `key: value` under a
    `compression:` (or `idle`) ancestor wins; quotes and digit underscores (160_000) are stripped."""
    out = dict.fromkeys(LEVER_KEYS)
    try:
        text = (Path(profile_dir) / 'config.yaml').read_text(encoding='utf-8')
    except FileNotFoundError:
        return out
    except (OSError, UnicodeDecodeError):
        return dict.fromkeys(LEVER_KEYS, UNREADABLE)
    stack = []  # [(indent, key)] of enclosing mappings
    for line in text.splitlines():
        k = re.match(r'^( *)[^\s#][^:#]*:', line)  # any key-like line closes deeper/equal sections, whatever its name
        if not k:
            continue
        indent = len(k.group(1))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        m = re.match(r'^ *([A-Za-z_]+)\s*:\s*(.*?)\s*(?:#.*)?$', line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        if not val:
            stack.append((indent, key))
        elif key in out and out[key] is None and SECTIONS & {k for _, k in stack}:
            n = re.fullmatch(r'(["\']?)(-?\d[\d_]*(?:\.\d+)?)\1', val)
            if n:
                txt = n.group(2).replace('_', '')
                out[key] = float(txt) if '.' in txt else int(txt)
    return out


def start(path, name, lever, from_text, profiles, note, home, now=None):
    now = now or time.time()
    exps = load(path)
    if any(e['name'] == name for e in exps):
        raise ValueError(f'experiment {name!r} already exists')
    key, _, want = lever.partition('=')
    key = key.rsplit('.', 1)[-1]  # compression.threshold_tokens -> threshold_tokens
    profiles = profiles or ['default']
    dirs = dict(sources.profile_dirs(Path(home), agents=False))
    snap = {p: config_snapshot(dirs[p]) if p in dirs else dict.fromkeys(LEVER_KEYS) for p in profiles}
    exp = dict(name=name, lever=key, expected=float(want) if want else None, profiles=profiles, note=note or '',
               started_at=parse_time(from_text, now), created_at=now, stopped_at=None, config_at_start=snap)
    save(path, exps + [exp])
    return exp


def stop(path, name, now=None):
    exps = load(path)
    exp = next((e for e in exps if e['name'] == name), None)
    if exp is None:
        raise ValueError(f'no experiment named {name!r}')
    if exp['stopped_at'] is None:
        exp['stopped_at'] = now or time.time()
        save(path, exps)
    return exp


def find(path, name):
    exp = next((e for e in load(path) if e['name'] == name), None)
    if exp is None:
        raise ValueError(f'no experiment named {name!r}')
    return exp


# ---- metrics ---------------------------------------------------------------------------------------------------------

def _n(r, k):
    return r.get(k) or 0


def _day(ts):
    return datetime.date.fromtimestamp(ts).isoformat()


def window_metrics(rows, meta, mult, a, b, weights=None):
    """All metrics for ledger rows of the chosen profiles with a <= started_at < b. Per-session list kept for the bootstrap."""
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    inw = [r for r in rows if a <= r['started_at'] < b]
    mains = defaultdict(list)
    for r in inw:
        if r['kind'] == 'main' and r['session_id']:
            mains[r['session_id']].append(r)
    parts, per, models = Counter(), {}, Counter()
    prompts, hours, idle_n, idle_tok, over = [], 0.0, 0, 0, 0
    for sid, calls in mains.items():
        calls.sort(key=lambda c: c['started_at'])
        wu = 0.0
        for k, c in enumerate(calls):
            model = c.get('model') or (meta.get(sid) or {}).get('model') or 'unknown'
            models[model] += 1
            w = _weighted(c, weights, _multiplier(model, mult))
            wu += sum(w.values())
            parts.update(w)
            prompts.append(_n(c, 'input_tokens'))
            if k and c['started_at'] - (calls[k - 1]['ended_at'] or calls[k - 1]['started_at']) > IDLE_GAP \
                    and _n(c, 'cache_write_tokens') >= REBUILD_MIN:
                idle_n, idle_tok = idle_n + 1, idle_tok + _n(c, 'cache_write_tokens')
        per[sid] = (wu, len(calls))
        hours += ((calls[-1]['ended_at'] or calls[-1]['started_at']) - calls[0]['started_at']) / 3600
        over += max(_n(c, 'input_tokens') for c in calls) > CAP
    n, total = len(prompts), sum(parts.values())
    comp = compress.summarize([e for e in compress.events(rows) if a <= e['ts'] < b])
    share = lambda k: round(parts[k] / total, 4) if total else None
    return dict(calls=n, sessions=len(mains), active_days=len({_day(r['started_at']) for sid in mains for r in mains[sid]}),
                weighted=round(total), wu_per_call=round(total / n, 2) if n else None,
                wu_per_session_hour=round(total / hours, 1) if hours else None,
                cache_write_share=share('cache_write'), cache_read_share=share('cache_read'), output_share=share('output'),
                prompt_mean=round(mean(prompts)) if prompts else None, prompt_median=round(median(prompts)) if prompts else None,
                compression_events=comp['n'], compression_cache_write_after_median=comp['median_cache_write_after'],
                compression_rebuild_share=comp['rebuild_share'], idle_rebuilds=idle_n, idle_rebuild_tokens=idle_tok,
                sessions_over_cap=over, calls_per_session=round(n / len(mains), 1) if mains else None,
                model_mix={m: round(100 * c / n, 1) for m, c in sorted(models.items(), key=lambda kv: -kv[1])[:6]},
                _per_session=list(per.values()))


def _ratio(sample):
    return sum(w for w, _ in sample) / sum(c for _, c in sample)


def bootstrap(before, after, seed=SEED, reps=BOOT):
    """Seeded 90% interval of ratio(after) - ratio(before), ratio = sum(wu) / sum(calls) (the table's wu/call), resampling
    whole sessions (not calls). Sides are lists of (wu, calls). Returns (diff, lo, hi) or None if either side is empty."""
    if not before or not after:
        return None
    rng = random.Random(seed)
    diffs = sorted(_ratio(rng.choices(after, k=len(after))) - _ratio(rng.choices(before, k=len(before))) for _ in range(reps))
    return _ratio(after) - _ratio(before), diffs[int(0.05 * reps)], diffs[int(0.95 * reps) - 1]


def _overlap(a, b):
    return a[0] <= b[1] and b[0] <= a[1]


def compare(before, after, control=None):
    """Verdict + interval for one before/after pair of window_metrics. 'improved' needs >=10% reduction with the 90%
    interval excluding 0 and no rise in the share of compressions followed by a rebuild, and is downgraded to
    'inconclusive' when the model mix shifted > MIX_FLAG points or the neutral control (a (before, after) pair of
    window_metrics) moved the same way (its 90% interval below 0) or its interval overlaps this one."""
    sb, sa = before['_per_session'], after['_per_session']
    enough = (len(sb) >= MIN_SESSIONS and len(sa) >= MIN_SESSIONS) or (
        min(len(sb), len(sa)) >= MIN_SESSIONS_DAYS and min(before['active_days'], after['active_days']) >= MIN_DAYS)
    bt = bootstrap(sb, sa)
    if not enough or bt is None or not _ratio(sb):
        return dict(verdict='too little data', sessions=(len(sb), len(sa)), days=(before['active_days'], after['active_days']),
                    diff=None, rel=None, interval_rel=None, note='need >=30 sessions each side, or >=10 sessions and >=3 active days each side')
    diff, lo, hi = bt
    base, thr = _ratio(sb), THRESHOLD
    rb, ra = before['compression_rebuild_share'], after['compression_rebuild_share']
    rebuild_up = rb is not None and ra is not None and ra > rb
    verdict = 'no detectable change'
    if lo > 0:
        verdict = 'worse'
    elif hi < 0 and -diff / base >= thr and not rebuild_up:
        verdict = 'improved'
    note = ''
    if hi < 0 and verdict == 'no detectable change':
        note = 'below the pre-declared 10% threshold' if -diff / base < thr else 'compression-after-rebuild share rose'
    if verdict == 'improved':
        if mix_shift(before, after) > MIX_FLAG:
            verdict = 'inconclusive (model mix shifted)'
        elif control:
            c = compare(*control)
            if c['interval_rel'] is None:
                verdict = 'improved (control not checked)'
                note = (note + '; ' if note else '') + 'control insufficient; not checked'
            elif (c['interval_rel'][1] < 0 or _overlap(c['interval_rel'], (lo / base, hi / base))):
                verdict = 'inconclusive (control moved similarly)'
    return dict(verdict=verdict, sessions=(len(sb), len(sa)), days=(before['active_days'], after['active_days']),
                diff=round(diff, 2), rel=round(diff / base, 4), interval_rel=(round(lo / base, 4), round(hi / base, 4)), note=note)


def mix_shift(before, after):
    """Largest model-share change in percentage points over the models seen."""
    return max((abs(after['model_mix'].get(m, 0) - before['model_mix'].get(m, 0)) for m in {*before['model_mix'], *after['model_mix']}),
               default=0.0)


def _compare_profiles(rows, meta, mult, profiles, windows):
    sel = [r for r in rows if r['profile'] in profiles]
    b0, a0, e = windows
    before, after = window_metrics(sel, meta, mult, b0, a0), window_metrics(sel, meta, mult, a0, e)
    base = window_metrics(sel, meta, mult, a0 - BASELINE_DAYS * 86400, a0)
    return before, after, base


def config_warnings(exp, home):
    dirs, out = dict(sources.profile_dirs(Path(home), agents=False)), []
    for p in exp['profiles']:
        then, now = exp['config_at_start'].get(p, {}), config_snapshot(dirs[p]) if p in dirs else dict.fromkeys(LEVER_KEYS)
        k = exp['lever']
        if k not in LEVER_KEYS:
            out.append(f'lever {k!r} is not one of the snapshot keys; config not checked')
        elif then.get(k) == UNREADABLE:
            out.append(f'{p}: config.yaml was unreadable at start (lever state unknown)')
        elif then.get(k) is None:
            out.append(f'{p}: {k} not set (default) in config.yaml at start (lever may not be applied)')
        elif exp.get('expected') is not None and then[k] != exp['expected']:
            out.append(f"{p}: {k}={then[k]} at start, expected {exp['expected']:g}")
        if k in LEVER_KEYS and now.get(k) != then.get(k):
            show = lambda v: 'not set (default)' if v is None else v
            out.append(f'{p}: {k} changed since start ({show(then.get(k))} -> {show(now.get(k))})')
    return out


# ---- quality guard ---------------------------------------------------------------------------------------------------

def _wilson90(k, n):
    p, z2 = k / n, Z90 ** 2
    d = 1 + z2 / n
    c, h = (p + z2 / (2 * n)) / d, Z90 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def pass_rate_diff(kb, nb, ka, na):
    """(after - before pass rate, lo, hi): Newcombe hybrid-score 90% interval from two Wilson intervals. n > 0 each."""
    pb, pa = kb / nb, ka / na
    (lb, ub), (la, ua) = _wilson90(kb, nb), _wilson90(ka, na)
    d = pa - pb
    return d, d - math.sqrt((pa - la) ** 2 + (ub - pb) ** 2), d + math.sqrt((ua - pa) ** 2 + (pb - lb) ** 2)


def _side(tasks):
    if not tasks:
        return dict(outcomes=0, passed=0, pass_rate=None, weighted_per_success=None, weighted_per_success_ci95=None,
                    partially_unknown=0, cost_unknown=0)
    r = outcomes.report(tasks)
    return dict(outcomes=r['tasks'], passed=r['passed'], pass_rate=r['pass_rate'], weighted_per_success=r['weighted_per_success'],
                weighted_per_success_ci95=r['weighted_per_success_ci95'], partially_unknown=r['partially_unknown'],
                cost_unknown=r['unjoined'])


def _task_keys(t, tree, rows, profiles):
    """Every ledger row a joined task covers, known usage or not (join() keeps only the known ones in rowweights)."""
    if t['session_id']:
        return [k for k, _ in tree.get(t['session_id'], ())]
    return [outcomes._key(r) for r in rows if r['profile'] in profiles and t['start'] <= r['started_at'] <= t['end']]


def quality(tasks, rows, meta, mult, profiles, windows, reason=None):
    """Pass rate and weighted units per verified success, before vs after, from outcomes joined to the ledger. A task
    counts only if it covers at least one call of an affected profile and ALL its calls fall inside one window, so its
    cost never crosses the start; spanning tasks are skipped and counted. Outcomes that share calls are not independent
    observations: the guard is then withheld. status: held | regressed | unclear | not checked."""
    b0, a0, e = windows
    sides, skipped, profiles = {'before': [], 'after': []}, Counter(), set(profiles)
    keys = {}
    if tasks:
        info = {outcomes._key(r): (r['started_at'], r['profile']) for r in rows}
        tree = outcomes.subtree_rows(rows, meta, mult)
        for t in outcomes.join(tasks, rows, meta, mult, window_profiles=profiles):
            if t['cost'] is None and not t['usage_unknown']:  # all-unknown-usage tasks still count for pass rate
                skipped['not joined to the ledger'] += 1
                continue
            ks = _task_keys(t, tree, rows, profiles)
            if not {info[k][1] for k in ks} & profiles:
                skipped['other profiles only'] += 1
                continue
            lo, hi = min(info[k][0] for k in ks), max(info[k][0] for k in ks)
            side = 'before' if b0 <= lo and hi < a0 else 'after' if a0 <= lo and hi < e else None
            if side:
                sides[side].append(t)
                keys[t['id']] = ks
            elif hi < b0 or lo >= e:
                skipped['outside both windows'] += 1
            else:
                skipped['spans a window edge'] += 1
    before, after = _side(sides['before']), _side(sides['after'])
    uses = Counter(k for ks in keys.values() for k in set(ks))
    shared = sum(any(uses[k] > 1 for k in ks) for ks in keys.values())
    out = dict(before=before, after=after, skipped=dict(skipped), shared_calls=shared, diff=None, interval=None,
               min_outcomes=QUALITY_MIN, margin=QUALITY_MARGIN)
    nb, na = before['outcomes'], after['outcomes']
    if min(nb, na) < QUALITY_MIN:
        why = reason or f'{nb} before / {na} after joined outcomes; need >={QUALITY_MIN} each side'
    elif shared:
        why = f'{shared} outcomes share calls with another, so they are not independent; record one outcome per session'
    elif not before['passed'] + after['passed']:
        why = 'no verified successes on either side'
    else:
        why = None
    if why:
        out.update(status='not checked', reason=why)
        return out
    d, lo, hi = pass_rate_diff(before['passed'], nb, after['passed'], na)
    status = 'regressed' if hi < 0 else 'held' if lo >= -QUALITY_MARGIN else 'unclear'
    out.update(status=status, diff=round(d, 4), interval=(round(lo, 4), round(hi, 4)), reason={
        'regressed': 'pass rate fell (90% interval entirely below 0)',
        'held': f'pass rate drop ruled out beyond {100 * QUALITY_MARGIN:.0f} points (90% interval)',
        'unclear': f'cannot yet rule out a pass-rate drop over {100 * QUALITY_MARGIN:.0f} points'}[status])
    return out


def load_outcomes(home, results=None):
    """(tasks or None, reason) for the quality guard: --results files, else the outcome store. Never raises on input:
    a missing store means 'no outcomes recorded'; an unreadable one is named by error class only (its message can
    carry paths or task ids, and the reason lands in --json)."""
    try:
        return (outcomes.load_tasks(results) if results else outcomes.load_store(Path(home))[0]), None
    except outcomes.NoOutcomes:
        return None, 'no outcomes recorded'
    except outcomes.InputError as e:
        return None, f'outcomes unreadable ({type(e).__name__}); `tokenscope outcomes` shows why'


def gated(verdict, q):
    """Cost verdict after the quality guard: improvements need quality 'held'; a regression is always surfaced."""
    s = q['status']
    if s == 'regressed':
        return 'rejected (quality regressed)' if verdict.startswith('improved') else f'{verdict} (quality regressed)'
    if s == 'held' or not verdict.startswith('improved'):
        return verdict
    tag = 'quality unclear' if s == 'unclear' else 'quality not checked'
    return f'{verdict[:-1]}; {tag})' if verdict.endswith(')') else f'{verdict} ({tag})'


def next_steps(r):
    """Plain next actions for the guided baseline -> change -> verify loop."""
    name, v, q, out = r['name'], r['verdict'], r['quality'], []
    if r['config_warnings']:
        out.append('check the lever is really applied (see WARNING lines), then re-run the report')
    if r['vs_same_length']['verdict'] == 'too little data':
        sb, sa = r['vs_same_length']['sessions']
        if not sb and sa:  # a longer run only reaches further back into the same empty past: waiting cannot fix it
            out.append('no ledger data before the start, so this can never conclude: revert the lever for a baseline period, '
                       f'`tokenscope experiment stop {name}`, then start a new experiment when you re-apply it')
        else:
            out.append(f'keep it running: {sb} sessions before / {sa} after; need >=30 each side (or >=10 and >=3 active days)')
    if q['status'] == 'not checked':
        out.append(f"record one outcome per agent session: `tokenscope outcome record --id ID --passed|--failed --session SID` "
                   f"(or `tokenscope outcome run --session SID -- <your test command>`; without --session it only joins calls made "
                   f"while the command runs); need >={QUALITY_MIN} on each side of the change")
    elif q['status'] == 'unclear':
        out.append('record more outcomes: the pass rate cannot yet rule out a drop')
    if v == 'rejected (quality regressed)' or v.endswith('(quality regressed)'):
        out.append(f'revert the change: the pass rate fell; then `tokenscope experiment stop {name}`')
    elif v == 'improved':
        out.append(f"keep the change: cheaper per call with quality held; `tokenscope experiment stop {name}` to freeze the result")
    elif v.startswith('inconclusive'):
        out.append('run longer, or name an unaffected profile with --control')
    elif v in ('worse', 'no detectable change') and r['running']:
        out.append(f'nothing saved so far: consider reverting, then `tokenscope experiment stop {name}`')
    return out


def report(exp, rows, meta, mult, home, control=None, now=None, tasks=None, outcomes_reason=None):
    """tasks: outcome tasks (outcomes.load_store / load_tasks) for the quality guard; None = none recorded."""
    now = now or time.time()
    s, e = exp['started_at'], min(exp['stopped_at'] or now, now)
    length = max(e - s, 0)
    wins = (s - length, s, e)
    before, after, base = _compare_profiles(rows, meta, mult, exp['profiles'], wins)
    if control is None:  # the unaffected profile with most calls in the compared windows
        vol = Counter(r['profile'] for r in rows if r['kind'] == 'main' and s - length <= r['started_at'] < e and r['profile'] not in exp['profiles'])
        control = vol.most_common(1)[0][0] if vol else None
    ctl, cpair, cpair14 = None, None, None
    if control:
        cb, ca, cbase = _compare_profiles(rows, meta, mult, [control], wins)
        cpair, cpair14 = (cb, ca), (cbase, ca)
        ctl = dict(profile=control, **compare(cb, ca), calls=(cb['calls'], ca['calls']))
    cmp_, cmp14 = compare(before, after, cpair), compare(base, after, cpair14)
    shift = mix_shift(before, after)
    conf = [f"model mix shifted {shift:.0f} points" + (' (>15: flagged)' if shift > MIX_FLAG else ''),
            'project mix not controlled (same profile, different tasks)',
            f"workload size: {before['calls']} calls before vs {after['calls']} after"]
    strip = lambda m: {k: v for k, v in m.items() if k != '_per_session'}
    q = quality(tasks, rows, meta, mult, exp['profiles'], wins, outcomes_reason or (None if tasks else 'no outcomes recorded'))
    r = dict(name=exp['name'], lever=exp['lever'], profiles=exp['profiles'], running=exp['stopped_at'] is None, note=NOTE,
             started_at=s, days_elapsed=round(length / 86400, 2), verdict=gated(cmp_['verdict'], q), vs_same_length=cmp_, vs_14d_baseline=cmp14,
             quality=q, before=strip(before), after=strip(after), baseline_14d=strip(base), neutral_control=ctl, model_mix_shift_points=round(shift, 1),
             model_mix_flag=shift > MIX_FLAG, confounders=conf, config_warnings=config_warnings(exp, home),
             threshold=f'>=10% fewer weighted units per call, 90% interval excluding 0, no rise in compression-after-rebuilds, and pass '
                       f'rate held: >={QUALITY_MIN} outcomes each side, 90% interval rules out a drop over {100 * QUALITY_MARGIN:.0f} points')
    r['next'] = next_steps(r)
    return r


def status(exp, rows, meta, mult, home, now=None, tasks=None, outcomes_reason=None):
    """Short row for the digest: name, days elapsed, verdict, min-data status, quality guard."""
    r = report(exp, rows, meta, mult, home, now=now, tasks=tasks, outcomes_reason=outcomes_reason)
    v, c = r['vs_same_length'], r['neutral_control']
    return dict(name=r['name'], lever=r['lever'], running=r['running'], days_elapsed=r['days_elapsed'], verdict=r['verdict'],
                min_data='met' if v['verdict'] != 'too little data' else 'not met', sessions=v['sessions'],
                rel=v['rel'], interval_rel=v['interval_rel'], control=c, quality=r['quality']['status'], next=r['next'], note=r['note'])


def lower_bound(exp, now):
    """Earliest ledger timestamp report() needs: the same-length before window or the 14-day baseline, whichever is older,
    less QUALITY_LOAD_MARGIN so an outcome's session that began just before the before window shows its earlier calls
    (and is skipped as spanning) instead of being anchored at its first loaded call."""
    s = exp['started_at']
    return min(s - max((exp['stopped_at'] or now) - s, 0), s - BASELINE_DAYS * 86400) - QUALITY_LOAD_MARGIN


# ---- rendering -------------------------------------------------------------------------------------------------------

def render(r):
    f = lambda v: '-' if v is None else (f'{v:,}' if isinstance(v, int) else f'{v:g}')
    pc = lambda v: '-' if v is None else f'{100 * v:.1f}%'
    L = [f"experiment {r['name']}: {r['lever']} on {', '.join(r['profiles'])}; {'running' if r['running'] else 'stopped'}, "
         f"{r['days_elapsed']}d, from {datetime.datetime.fromtimestamp(r['started_at']):%Y-%m-%d %H:%M} ({r['note']})"]
    L.append(f"VERDICT: {r['verdict']}")
    v = r['vs_same_length']
    iv = '' if v['interval_rel'] is None else f" {100 * v['rel']:+.1f}% (90% interval {100 * v['interval_rel'][0]:+.1f}..{100 * v['interval_rel'][1]:+.1f}%)"
    L.append(f"cost vs same-length before: {v['verdict']}{iv}; sessions {v['sessions'][0]}/{v['sessions'][1]}, active days "
             f"{v['days'][0]}/{v['days'][1]}" + (f"; {v['note']}" if v['note'] else ''))
    w = r['vs_14d_baseline']
    L.append(f"vs 14d baseline: {w['verdict']}" + ('' if w['rel'] is None else f" {100 * w['rel']:+.1f}% (90% {100 * w['interval_rel'][0]:+.1f}..{100 * w['interval_rel'][1]:+.1f}%)"))
    c = r['neutral_control']
    L.append('control profile change: ' + ('none with data' if not c else f"{c['profile']} same windows {c['verdict']}"
             + ('' if c['rel'] is None else f" {100 * c['rel']:+.1f}% (90% {100 * c['interval_rel'][0]:+.1f}..{100 * c['interval_rel'][1]:+.1f}%), calls {c['calls'][0]}/{c['calls'][1]}")))
    q, pc1 = r['quality'], (lambda v: '-' if v is None else f'{100 * v:.1f}%')
    L.append(f"quality: {q['status']} ({q['reason']})" + ('' if q['diff'] is None else
             f"; pass rate {100 * q['diff']:+.1f} points (90% {100 * q['interval'][0]:+.1f}..{100 * q['interval'][1]:+.1f})"))
    for side in ('before', 'after'):
        s_ = q[side]
        if s_['outcomes']:
            L.append(f"  {side}: {s_['passed']}/{s_['outcomes']} passed ({pc1(s_['pass_rate'])}), weighted per verified success "
                     + ('undefined' if s_['weighted_per_success'] is None else f"{s_['weighted_per_success']:,.1f}")
                     + (f" ({s_['partially_unknown']} with some unknown usage: a lower bound)" if s_['partially_unknown'] else '')
                     + (f"; {s_['cost_unknown']} with no usage reported count for pass rate only" if s_['cost_unknown'] else ''))
    if q['skipped']:
        L.append('  outcomes not counted: ' + ', '.join(f'{n} {k}' for k, n in sorted(q['skipped'].items())))
    L.append(f"{'metric':<30}{'before':>12}{'after':>12}{'14d base':>12}")
    for label, k, fmt in (('weighted units / call', 'wu_per_call', f), ('wu / main-session-hour', 'wu_per_session_hour', f),
                          ('cache_write share', 'cache_write_share', pc), ('cache_read share', 'cache_read_share', pc),
                          ('output share', 'output_share', pc), ('prompt mean', 'prompt_mean', f), ('prompt median', 'prompt_median', f),
                          ('compression events', 'compression_events', f), ('  cache_write after (median)', 'compression_cache_write_after_median', f),
                          ('  rebuilt after compression', 'compression_rebuild_share', pc), ('idle rebuilds', 'idle_rebuilds', f),
                          ('  idle rebuild tokens', 'idle_rebuild_tokens', f), ('sessions > 160K', 'sessions_over_cap', f),
                          ('calls / session', 'calls_per_session', f), ('active days', 'active_days', f), ('total calls', 'calls', f)):
        L.append(f"{label:<30}{fmt(r['before'][k]):>12}{fmt(r['after'][k]):>12}{fmt(r['baseline_14d'][k]):>12}")
    L.append('model mix after: ' + ', '.join(f'{m} {p}%' for m, p in list(r['after']['model_mix'].items())[:3]))
    L.append('confounders: ' + '; '.join(r['confounders']))
    L += ['WARNING: ' + w_ for w_ in r['config_warnings']]
    L.append('meaningful = ' + r['threshold'])
    L += ['NEXT: ' + s_ for s_ in r.get('next', ())]
    return '\n'.join(L)


def render_list(exps):
    return '\n'.join(f"{e['name']:<24}{e['lever']:<30}{','.join(e['profiles']):<16}{'running' if e['stopped_at'] is None else 'stopped':<9}"
                     f"from {datetime.datetime.fromtimestamp(e['started_at']):%Y-%m-%d %H:%M}" for e in exps) or 'no experiments'
