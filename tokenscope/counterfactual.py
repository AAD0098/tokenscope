"""`tokenscope counterfactual`: what would the recorded tasks have cost on another model, and is there evidence the
quality would have held? An offline ESTIMATE bounded by stated assumptions; weighted proxy units, not money, and
association, not proof. Nothing here calls a model or changes a request.

Cost side: every ledger row of the tasks is re-priced as if it had run on the target (its recorded tokens, the target's
configured multiplier, a sensitivity band on the token volume). Quality side: only what was observed. The target's pass
rate comes from the tasks it actually ran, never from an assumed rate, and is compared with the base tasks' own."""

import json
import random
import shlex
import sqlite3
import sys
from collections import defaultdict

from . import outcomes, sources
from .anomalies import QUALITY_MIN_TASKS, newcombe
from .core import identifier
from .diagnose import DEFAULT_WEIGHTS, usage_known, weighted

SCHEMA = 'tokenscope.counterfactual.v1'
LABEL = 'ESTIMATE, bounded by stated assumptions; weighted proxy units, not money; association, not proof'
DEFAULT_BAND = (0.75, 1.25)  # sensitivity band on token volume: an assumption, not a measurement
MAX_RESAMPLES = 100_000
MIN_STRATUM = QUALITY_MIN_TASKS  # target tasks needed in a stratum before it can be standardised against
MIXED = ('mixed', 'unknown')
CONFOUNDS = (
    'task difficulty: people pick a model per task, so the target\'s tasks are not the base tasks (--strata adjusts for the labelled part only)',
    'context drift: a different model reaches a different context size, cache state and number of turns than the recorded one',
    'non-determinism: one recorded run per task is one draw; small samples are wide, not hidden',
    'token behaviour: the target may use more or fewer tokens (verbosity, reasoning, tool calls); the band is a guess, not data',
)


class InputError(ValueError):
    pass


def price_factor(model, multipliers):
    """Multiplier of the longest configured key contained in `model`; None when none matches. Never a silent 1.0:
    a model nobody priced has an unknown cost."""
    hits = [(len(k), m) for k, m in (multipliers or {}).items() if model and k in model]
    return max(hits)[1] if hits else None


def units(row, factor, ratio=1.0, cold=False):
    """Weighted units of one ledger row priced at `factor`. cold: the prompt prefix is new to the model, so tokens read
    from cache are written instead (a model switch cannot hit the previous model's cache)."""
    if cold:
        read = row.get('cached_input_tokens') or 0
        row = dict(row, cached_input_tokens=0, cache_write_tokens=(row.get('cache_write_tokens') or 0) + read)
    return sum(weighted(row, DEFAULT_WEIGHTS, factor).values()) * ratio


def parse_band(text):
    try:
        lo, hi = (float(x) for x in str(text).split(','))
    except ValueError:
        raise InputError('--token-ratio must be LOW,HIGH, e.g. 0.75,1.25') from None
    if not 0 < lo <= 1 <= hi < 100:
        raise InputError('--token-ratio must satisfy 0 < LOW <= 1 <= HIGH')
    return lo, hi


def _same_name(a, b):
    return a in b or b in a


def _in(model, key):
    return model not in MIXED and key in model


def _rate(k, n):
    return None if not n else round(k / n, 4)


def _wilson(k, n):
    return None if not n else [round(x, 4) for x in outcomes.wilson(k, n)]


def _pct(vals, q):
    return outcomes._percentile(vals, q)


def _standardise(base, to, key, min_n):
    """Target pass rate re-weighted to the base tasks' mix over the `key` label (direct standardisation). A stratum
    where the target has fewer than `min_n` tasks is dropped together with its base tasks; the base rate is taken over
    the same tasks, so the two are comparable. None when nothing is left."""
    bs, ts = defaultdict(list), defaultdict(list)
    for tasks, into in ((base, bs), (to, ts)):
        for t in tasks:
            s = (t.get('labels') or {}).get(key)
            if s is not None:
                into[s].append(bool(t['passed']))
    used = [s for s in bs if len(ts.get(s, ())) >= min_n]
    nb = sum(len(bs[s]) for s in used)
    if not nb:
        return None
    return dict(p_to=sum(len(bs[s]) / nb * sum(ts[s]) / len(ts[s]) for s in used),
                p_base=sum(sum(bs[s]) for s in used) / nb, base_tasks=nb, strata=len(used),
                dropped_strata=len(bs) - len(used), labelled_base=sum(len(v) for v in bs.values()))


def _std_interval(base, to, key, min_n, seed, resamples):
    rng, ps, ds = random.Random(seed), [], []
    for _ in range(resamples):
        s = _standardise([base[rng.randrange(len(base))] for _ in base], [to[rng.randrange(len(to))] for _ in to], key, min_n)
        if s:
            ps.append(s['p_to'])
            ds.append(s['p_to'] - s['p_base'])
    if len(ps) < resamples // 2:  # most resamples lost every stratum: the estimate is not stable enough to bound
        return None, None
    return [_pct(ps, 0.025), _pct(ps, 0.975)], [_pct(ds, 0.025), _pct(ds, 0.975)]


def _quality(base, to, strata, min_stratum, seed, resamples):
    """Observed quality of the target on its own tasks, and what it is compared with. Returns the block plus the
    (low, point, high) pass rate the counterfactual cost per success is divided by (None when unknown)."""
    k, n = sum(bool(t['passed']) for t in to), len(to)
    kb, nb = sum(bool(t['passed']) for t in base), len(base)
    q = dict(target_tasks=n, target_passed=k, target_pass_rate=_rate(k, n), target_wilson95=_wilson(k, n),
             base_tasks=nb, base_passed=kb, base_pass_rate=_rate(kb, nb), base_wilson95=_wilson(kb, nb),
             small_sample=min(n, nb) < outcomes.MIN_RELIABLE_N, adjustment=None, difference=None, difference_ci95=None)
    if not n:
        q['verdict'] = 'no recorded tasks on the target: quality unknown'
        return q, None
    est = lambda p, ci: (ci[0], p, ci[1])
    rates = est(k / n, outcomes.wilson(k, n))
    diff = None
    if min(n, nb) >= QUALITY_MIN_TASKS:
        lo, hi = newcombe(k, n, kb, nb)
        diff = (k / n - kb / nb, lo, hi)
    if strata:
        s = _standardise(base, to, strata, min_stratum)
        if s is None:
            q['adjustment'] = (f'unavailable: no `{strata}` stratum has {min_stratum}+ target tasks and base tasks; '
                               'the rates are unadjusted')
        else:
            pci, dci = _std_interval(base, to, strata, min_stratum, seed, resamples)
            q['adjustment'] = dict(label=strata, strata_used=s['strata'], strata_dropped=s['dropped_strata'],
                                   base_tasks_covered=s['base_tasks'], base_tasks_labelled=s['labelled_base'],
                                   standardised_target_pass_rate=round(s['p_to'], 4),
                                   standardised_target_ci95=None if pci is None else [round(x, 4) for x in pci],
                                   base_pass_rate_same_tasks=round(s['p_base'], 4))
            if pci is None:
                q['adjustment']['note'] = 'interval unstable (too many resamples lost every stratum); unadjusted rates kept'
            else:
                rates = (pci[0], s['p_to'], pci[1])
                diff = (s['p_to'] - s['p_base'], dci[0], dci[1]) if min(n, nb) >= QUALITY_MIN_TASKS else None
    if diff:
        q['difference'], q['difference_ci95'] = round(diff[0], 4), [round(diff[1], 4), round(diff[2], 4)]
        q['verdict'] = ('pass rate lower than the base tasks\'' if diff[2] < 0 else
                        'pass rate higher than the base tasks\'' if diff[1] > 0 else 'no detectable difference in pass rate')
    else:
        q['verdict'] = f'too few tasks (need {QUALITY_MIN_TASKS}+ on each side)'
    return q, tuple(round(max(0.0, min(1.0, x)), 4) for x in rates)


def _per_success(cost, p):
    return None if not p else cost / p


def _target_block(key, joined, by_key, meta, multipliers, base_key, band, strata, min_stratum, quality_target, seed, resamples):
    to = [t for t in joined if _in(t['_model'], key)]
    base = [t for t in joined if (_in(t['_model'], base_key) if base_key else not _in(t['_model'], key))]
    if base_key and (_same_name(key, base_key) or {id(t) for t in to} & {id(t) for t in base}):
        raise InputError(f'--from {base_key!r} and --to {key!r} match the same recorded model')
    out = dict(target=key, multiplier=price_factor(key, multipliers), base_tasks=len(base), target_tasks=len(to))
    if not base:
        return dict(out, verdict='no joined base tasks: nothing to re-price', cost=None, quality=None)
    rep = outcomes.report(base, seed, resamples)
    rows = {}
    for t in base:
        rows.update(t['rowweights'])
    n, cps = len(base), rep['weighted_per_success']
    assumed = sum(price_factor(by_key[k].get('model') or (meta.get(by_key[k].get('session_id')) or {}).get('model'), multipliers) is None for k in rows)
    actual = dict(total=rep['total_weighted'], per_task=round(rep['total_weighted'] / n, 2), successes=rep['joined_successes'],
                  rows_with_assumed_multiplier=assumed,
                  per_success=cps, per_success_ci95=rep['weighted_per_success_ci95'],
                  partially_unknown_tasks=rep['partially_unknown'], overlapping_tasks=rep['overlapping_tasks'])
    f = out['multiplier']
    if f is None or f <= 0:
        cost, cf = None, {}
        out['price_note'] = (f'no multiplier configured for {key!r}: its cost is unknown, not 1.0 '
                             f'(pass --multipliers {shlex.quote("{" + json.dumps(key) + ": <factor>}")} or set it in limits.json)')
    else:
        known = [k for k in rows if usage_known(by_key[k])]  # rowweights holds known rows only; the guard keeps it that way
        cf = {r: sum(units(by_key[k], f, r) for k in known) / n for r in (band[0], 1.0, band[1])}
        cost = dict(per_task_low=round(cf[band[0]], 2), per_task=round(cf[1.0], 2), per_task_high=round(cf[band[1]], 2),
                    change_vs_actual_pct=[round((cf[r] * n / rep['total_weighted'] - 1) * 100, 1) if rep['total_weighted'] else None
                                          for r in (band[0], 1.0, band[1])],
                    band=list(band), rows_repriced=len(known),
                    lower_bound=bool(actual['partially_unknown_tasks']))
        if cps is not None:  # per_task x n / successes: the pass rate the target needs for the same cost per success
            cost['break_even_pass_rate'] = [None if not actual['per_task'] else round(cf[r] / cps, 4) for r in (band[0], 1.0, band[1])]
    q, rates = _quality(base, to, strata, min_stratum, seed, resamples)
    if q.get('target_wilson95') and quality_target is not None:
        lo, hi = (rates[0], rates[2]) if rates else (None, None)
        q['target'] = quality_target
        q['meets_target'] = 'no evidence' if lo is None else 'meets' if lo >= quality_target else 'below' if hi < quality_target else 'unclear'
    elif quality_target is not None:
        q['target'], q['meets_target'] = quality_target, 'no evidence'
    out.update(actual=actual, cost=cost, quality=q)
    note = ' (baseline partly assumed: some recorded models have no multiplier)' if assumed else ''
    if cost is None:
        out['verdict'] = 'unknown: target has no price'
    elif cps is None:
        out['verdict'] = outcomes.UNDEFINED.replace('joined', 'base') + '; no cost per success to compare'
    elif rates is None:
        out['verdict'] = 'cost only: quality on the target is unknown, so no cost-per-success claim'
    else:
        lo_c, hi_c = _per_success(cf[band[0]], rates[2]), _per_success(cf[band[1]], rates[0])
        out['per_success'] = dict(point=None if not rates[1] else round(cf[1.0] / rates[1], 2),
                                  low=None if lo_c is None else round(lo_c, 2), high=None if hi_c is None else round(hi_c, 2),
                                  pass_rate_used=list(rates))
        ref = rep['weighted_per_success_ci95'] or [cps, cps]
        out['verdict'] = ('cheaper per verified success (bounded)' if hi_c is not None and hi_c < ref[0] else
                          'more expensive per verified success (bounded)' if lo_c is not None and lo_c > ref[1] else
                          'inconclusive: the ranges overlap')
    out['verdict'] += note
    return out


def compare(tasks, rows, meta, multipliers, targets=None, base=None, band=DEFAULT_BAND, strata=None,
            min_stratum=MIN_STRATUM, quality_target=None, seed=0, resamples=2000, window_profiles=None):
    """tasks: parsed outcome tasks (outcomes.load_tasks / load_store). One block per target model."""
    cur = outcomes.join(tasks, rows, meta, multipliers, window_profiles)
    joined = [t for t in cur if t['cost'] is not None]
    for t in joined:
        t['_model'] = outcomes._dominant(t, 0)
    by_key = {(r['profile'], r['event_id']): r for r in rows}
    seen = sorted({t['_model'] for t in joined} - set(MIXED))
    chosen = list(targets) if targets else [m for m in seen if not base or not _same_name(m, base)]
    skipped = [] if targets else [m for m in seen if base and m != base and _same_name(m, base)]
    blocks = [_target_block(k, joined, by_key, meta, multipliers, base, band, strata, min_stratum, quality_target, seed, resamples)
              for k in chosen]
    meeting = [b for b in blocks if (b.get('quality') or {}).get('meets_target') == 'meets' and b.get('cost')]
    best = min(meeting, key=lambda b: b['cost']['per_task'], default=None)
    return dict(schema=SCHEMA, label=LABEL, tasks=len(cur), joined=len(joined), unjoined=len(cur) - len(joined),
                base=base or 'every recorded task not dominated by the target', strata=strata, min_stratum=min_stratum,
                quality_target=quality_target, models_seen=seen, skipped_name_overlaps_base=skipped, mixed_tasks=sum(t['_model'] == 'mixed' for t in joined),
                assumptions=[f'token volume band {band[0]:g}-{band[1]:g}x applied to every token part (a sensitivity range, not a measurement)',
                             'the target\'s multiplier is applied to the recorded tokens of each row; cache read/write shares are kept',
                             'recorded cost uses the same multipliers as `outcomes` (a recorded model with no multiplier counts 1.0, as elsewhere in tokenscope)',
                             'the counterfactual pass rate is the target\'s observed pass rate on its own tasks, never an assumed one',
                             'a task is attributed to a model only when that model carries 80% of its known weighted units'],
                confounds=list(CONFOUNDS), targets=blocks,
                cheapest_meeting_target=None if best is None else best['target'])


def _n(v, d=0):
    return 'unknown' if v is None else f'{v:,.{d}f}'


def _p(v):
    return 'unknown' if v is None else f'{v:.1%}'


def _ci(ci, f=_p):
    return '' if not ci else f' [{f(ci[0])}-{f(ci[1])}]'


def _s(text):
    return ''.join(c if c.isprintable() else '?' for c in str(text))


def render(d):
    lines = [f"tokenscope counterfactual ({d['label']})",
             f"tasks {d['tasks']} (joined {d['joined']}, unjoined {d['unjoined']}, mixed-model {d['mixed_tasks']}); models seen: "
             f"{_s(', '.join(d['models_seen'])) or 'none'}; base: {_s(d['base'])}"]
    if d['skipped_name_overlaps_base']:
        lines.append(f"skipped as default targets because the name overlaps the base (pass --to to force): {_s(', '.join(d['skipped_name_overlaps_base']))}")
    if d['strata']:
        lines.append(f"confound adjustment: stratified by label `{_s(d['strata'])}` (target needs {d['min_stratum']}+ tasks per stratum)")
    for b in d['targets']:
        lines += ['', f"== if on {_s(b['target'])}: {b['verdict']}"]
        if b.get('price_note'):
            lines.append(_s(b['price_note']))
        if b.get('actual') is None:
            continue
        a, c, q = b['actual'], b['cost'], b['quality']
        lines.append(f"base tasks {b['base_tasks']}: actual {_n(a['per_task'])} units/task, "
                     f"{_n(a['per_success'], 1)}/success{_ci(a['per_success_ci95'], lambda x: _n(x, 1))}"
                     + (f" ({a['partially_unknown_tasks']} tasks with unknown-usage calls: lower bound)" if a['partially_unknown_tasks'] else ''))
        if a['rows_with_assumed_multiplier']:
            lines.append(f"  WARNING: {a['rows_with_assumed_multiplier']:,} recorded calls ran on a model with no multiplier and count 1.0 in the actual cost; the change below inherits that")
        if c and c['lower_bound']:
            lines.append('  cost on target is a lower bound: calls with unknown usage are left out')
        if c:
            ch = c['change_vs_actual_pct']
            lines.append(f"  cost on target: {_n(c['per_task'])} units/task (band {_n(c['per_task_low'])}-{_n(c['per_task_high'])}); "
                         f"change {ch[1]:+.1f}% (band {ch[0]:+.1f}% to {ch[2]:+.1f}%)" if ch[1] is not None else '  cost on target: unknown')
            if c.get('break_even_pass_rate') and c['break_even_pass_rate'][1] is not None:
                be = c['break_even_pass_rate'][1]
                lines.append(f"  break-even: the target must pass {_p(be) if be <= 1 else 'more than 100% (unreachable)'} of these tasks to cost no more per success")
        lines.append(f"  quality: target passed {q['target_passed']}/{q['target_tasks']}{_ci(q['target_wilson95'])}; "
                     f"base passed {q['base_passed']}/{q['base_tasks']}{_ci(q['base_wilson95'])}; {q['verdict']}"
                     + (f" ({q['difference']:+.1%}{_ci(q['difference_ci95'], lambda x: f'{x:+.1%}')})" if q['difference'] is not None else ''))
        adj = q['adjustment']
        if isinstance(adj, dict):
            lines.append(f"  adjusted for `{_s(adj['label'])}`: target {_p(adj['standardised_target_pass_rate'])}{_ci(adj['standardised_target_ci95'])} vs "
                         f"base {_p(adj['base_pass_rate_same_tasks'])} on the same {adj['base_tasks_covered']}/{adj['base_tasks_labelled']} labelled base tasks; "
                         f"{adj['strata_used']} strata used, {adj['strata_dropped']} dropped" + (f" ({adj['note']})" if adj.get('note') else ''))
        elif adj:
            lines.append(f'  adjustment {adj}')
        if q.get('target') is not None:
            lines.append(f"  quality target {q['target']:.0%}: {q['meets_target']}")
        if b.get('per_success'):
            ps = b['per_success']
            lines.append(f"  cost per verified success on target: {_n(ps['point'], 1)} (range {_n(ps['low'], 1)}-{'unbounded' if ps['high'] is None else _n(ps['high'], 1)}) vs {_n(a['per_success'], 1)} now")
        if q['small_sample']:
            lines.append(f"  small sample: fewer than {outcomes.MIN_RELIABLE_N} tasks on a side; read the ranges, not the points")
    if d['quality_target'] is not None:
        lines += ['', f"cheapest target meeting the {d['quality_target']:.0%} quality target (evidence lower bound): "
                      f"{d['cheapest_meeting_target'] or 'none with this evidence'}"]
    lines += ['', 'assumptions:'] + [f'  - {a}' for a in d['assumptions']] + ['confounds not removed:'] + [f'  - {c}' for c in d['confounds']]
    return '\n'.join(lines)


def _names(args):
    for what, vals in (('--to', args.to or []), ('--from', [args.from_] if args.from_ else []), ('--strata', [args.strata] if args.strata else [])):
        for v in vals:
            if not identifier(v):
                raise InputError(f'{what} must be a plain identifier (letters, digits, _.:/@+-)')


def run(args):
    home = sources.hermes_home(args.home)
    try:
        _names(args)
        if args.resamples > MAX_RESAMPLES:
            raise InputError(f'--resamples is limited to {MAX_RESAMPLES:,}')
        band = parse_band(args.token_ratio)
        if args.since is not None and args.results:
            raise InputError('--since filters the outcome store; it cannot be combined with --results')
        tasks, _ = (outcomes.load_tasks(args.results, args.format), {}) if args.results else outcomes.load_store(home, args.since)
        mult = {**(sources.load_config(home).get('multipliers') or {}), **(args.multipliers or {})}
        rows, meta = sources.load_requests(home), sources.load_sessions(home)
    except (InputError, outcomes.InputError) as e:
        print(f'tokenscope counterfactual: {e}', file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, ValueError) as e:  # loading only: a bug in the maths must not read as a data problem
        print(f'tokenscope counterfactual: could not read the ledger or state ({type(e).__name__})', file=sys.stderr)
        return 3
    try:
        d = compare(tasks, rows, meta, mult, args.to, args.from_, band, args.strata, args.min_stratum, args.quality_target,
                    args.seed, args.resamples, args.profile)
    except InputError as e:
        print(f'tokenscope counterfactual: {e}', file=sys.stderr)
        return 3
    print(json.dumps(d, indent=2) if args.json else render(d))
    return 0
