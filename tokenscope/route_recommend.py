"""`tokenscope route recommend`: search for a routing policy with `route simulate` as the only evaluator. Offline; nothing is
routed and nothing is written except an explicit --write policy file. Every number comes from routing.simulate and
routing.quality_evidence (pricing, switch penalty and the quality gate are not re-implemented here)."""

import json
import math
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from . import outcomes, routing, sources
from .core import identifier
from .counterfactual import InputError, parse_band, price_factor

SCHEMA = 'tokenscope.route.recommend.v1'
LABEL = ('RECOMMENDATION from an offline simulation; weighted proxy units, not money; quality evidence comes from '
         'different recorded tasks; nothing is routed')
MAX_RULES = 10
MAX_POOL = 50  # greedy tries at most this many of the best single rules per round
MAX_CANDIDATES = 1000
MIN_GAIN = 0.01  # a rule must lower the point units by >= 1% of actual units
FOLLOW_UP = 'test it with a paired experiment or `tokenscope eval` before relying on it'


def _sizes_percentiles(rows):
    sizes = sorted(r['input_tokens'] for r in rows if r['kind'] == 'main' and r.get('input_tokens') is not None)
    if not sizes:
        return []
    return sorted({max(1, round(sizes[min(len(sizes) - 1, int(q * (len(sizes) - 1) + 0.5))])) for q in (0.25, 0.5, 0.75)})


def candidates(rows, targets, max_candidates):
    """Single rules on pre-call features only, deduplicated, deterministic. Targets are interleaved round-robin so a cap
    never starves a target. -> (capped list, total before the cap)."""
    aux = sorted({r['aux_task'] for r in rows if r['kind'] == 'auxiliary' and r.get('aux_task')})
    profiles = sorted({r['profile'] for r in rows if r.get('profile')})
    sizes = _sizes_percentiles(rows)
    whens = ([(f'aux-{a}', dict(kind='auxiliary', aux_task=[a])) for a in aux] + [('aux-all', dict(kind='auxiliary'))]
             + [(f'main-lt{s}', dict(kind='main', input_tokens_lt=s)) for s in sizes]
             + [(f'main-first{k}', dict(kind='main', call_index_lt=k)) for k in (1, 2, 3, 5)]
             + [(f'profile-{p}', dict(profile=[p])) for p in profiles])
    out, seen = [], set()
    for label, when in whens:  # feature-major, target-minor: the cap cuts features, never a whole target
        for t in targets:
            rid = f'{label}-to-{t}'
            if rid not in seen and identifier(rid):
                seen.add(rid)
                out.append(dict(id=rid, when=when, route_to=t))
    return out[:max_candidates], len(out)


def _relevant(rows, since):
    """Rows the simulator needs to price the window: the window plus earlier calls of its sessions (call_index and the
    switch-penalty state follow every earlier call of a session). Sessions wholly before the window cannot matter."""
    sids = {r['session_id'] for r in rows if (r['started_at'] or 0) >= since and r.get('session_id')}
    return [r for r in rows if (r['started_at'] or 0) >= since or r.get('session_id') in sids]


def _split_tasks(tasks, all_rows, meta, mult, profile, cut):
    """(training tasks, holdout tasks). A task is judged by every ledger call it joins to (its session, delegated sessions,
    or its time window): training keeps it only if all of them are before the cut, holdout only if all are at or after it.
    A task straddling the cut, or one that joins to nothing, is in neither."""
    when = {(r['profile'], r['event_id']): r['started_at'] or 0 for r in all_rows}
    train, hold = [], []
    for t, j in zip(tasks, outcomes.join(tasks, all_rows, meta, mult, profile)):
        ts = [when[k] for k in j.get('rowweights') or ()]
        if j['cost'] is None or not ts:
            continue
        if max(ts) < cut:
            train.append(t)
        elif min(ts) >= cut:
            hold.append(t)
    return train, hold


def _policy(rules):
    return routing.parse_policy(dict(name='recommended', rules=rules, default=None))


def _eval(rows, meta, mult, rules, since, band, penalty):
    return routing.simulate(rows, meta, mult, _policy(rules), since, band, penalty)


def search(rows, meta, mult, targets, since, band, penalty, max_candidates):
    """-> (single-rule results [(rule, sim)], composed rules, sim of composed, candidates before the cap). Deterministic."""
    window = [r for r in rows if (r['started_at'] or 0) >= since]
    cands, total = candidates(window, targets, max_candidates)
    singles = [(c, _eval(rows, meta, mult, [c], since, band, penalty)) for c in cands]
    point = lambda d: d['simulated_units'][1]
    ranked = sorted(singles, key=lambda cs: (point(cs[1]), cs[0]['id']))
    if not ranked or ranked[0][1]['actual_units'] <= 0:
        return [], [], None, total
    actual = ranked[0][1]['actual_units']
    chosen, best = [ranked[0][0]], ranked[0][1]
    if actual - point(best) < MIN_GAIN * actual:
        return ranked, [], None, total
    # only rules that help on their own can be worth adding; the rest were already worse than nothing
    pool = [c for c, d in ranked[1:] if point(d) < actual][:MAX_POOL]
    while len(chosen) < MAX_RULES and pool:
        trials = [(point(d), c['id'], c, d) for c in pool for d in [_eval(rows, meta, mult, chosen + [c], since, band, penalty)]]
        p, _, c, d = min(trials, key=lambda x: x[:2])
        if point(best) - p < MIN_GAIN * actual:
            break
        chosen.append(c)
        best = d
        pool = [x for x in pool if x['id'] != c['id']]
    return ranked, chosen, best, total


def _inadmissible(t, ev, P):
    v = ev['by_model'][t]
    if not v['tasks']:
        return f'{t}: 0 recorded tasks, no lower bound (needs >= {P:g})'
    return f"{t}: {v['tasks']} recorded tasks, lower bound {v['wilson95'][0]:.2f} < {P:.2f}"


def recommend(all_rows, meta, mult, tasks, args, now):
    """all_rows: every successful ledger row of every profile, loaded once; filtered in memory."""
    band = parse_band(args.token_ratio)
    penalty = not args.no_switch_penalty
    P = args.quality_target
    since = now - args.days * 86400
    cut = None if not args.holdout_days else now - args.holdout_days * 86400
    if cut is not None and cut <= since:
        raise InputError('--holdout-days must be smaller than --days')
    at = lambda r: r['started_at'] or 0
    rows = [r for r in all_rows if not args.profile or r['profile'] in args.profile]
    if cut is None:
        train_rows, train_all = rows, all_rows
    else:  # nothing at or after the cut may influence the choice: rows, outcome joins, admissibility
        train_rows, train_all = [r for r in rows if at(r) < cut], [r for r in all_rows if at(r) < cut]
    train_tasks, hold_tasks = (tasks, []) if cut is None else _split_tasks(tasks, all_rows, meta, mult, args.profile, cut)
    train_rows = _relevant(train_rows, since)
    window = [r for r in train_rows if at(r) >= since]
    if not window:
        raise InputError('no recorded calls in the' + (' training' if cut else '') + ' window')
    if cut is not None and not any(at(r) >= cut for r in rows):
        raise InputError('no recorded calls in the holdout window')
    recorded = [price_factor(r.get('model'), mult) for r in window]
    top = max((f for f in recorded if f is not None), default=None)
    targets = sorted(args.to) if args.to else sorted(k for k, v in mult.items() if top is not None and v < top)
    for t in targets:
        f = price_factor(t, mult)
        if f is None or f <= 0:
            raise routing.PolicyError(f'no multiplier configured for {t!r}: cannot price it (pass --multipliers \'{{"{t}": <factor>}}\' or set it in limits.json)')
    ev = {t: routing.quality_evidence(train_tasks, train_all, meta, mult, [t], P, args.profile) for t in targets}
    admissible = [t for t in targets if ev[t]['gate'] == 'verified']
    rejected = [dict(model=t, tasks=ev[t]['by_model'][t]['tasks'], wilson_lower=(ev[t]['by_model'][t]['wilson95'] or [None])[0],
                     reason=_inadmissible(t, ev[t], P)) for t in targets if t not in admissible]
    d = dict(schema=SCHEMA, label=LABEL, quality_target=P, days=args.days, holdout_days=args.holdout_days or None,
             sample='OUT-OF-SAMPLE holdout reported' if cut else 'IN-SAMPLE', targets=targets, admissible_targets=admissible,
             inadmissible_targets=rejected, recommended=False, policy=None, reasons=[], candidates=[], caveats=[])
    d['caveats'] = list(routing.CAVEATS) + [
        'thresholds were chosen on the same data they are scored on: IN-SAMPLE' if not cut else
        f'rules and admissibility use only data before the last {args.holdout_days:g} days; the last {args.holdout_days:g} days are the OUT-OF-SAMPLE check',
        FOLLOW_UP]
    if not targets:
        d['reasons'].append('no target model: none has a multiplier lower than the highest recorded model')
    if not admissible:
        d['reasons'] += [r['reason'] for r in rejected]
        d['reasons'].append('no admissible target model: no recommendation')
        return d
    ranked, chosen, best, total = search(train_rows, meta, mult, admissible, since, band, penalty, args.max_candidates)
    if total > args.max_candidates:
        d['reasons'].append(f'candidates truncated: {args.max_candidates} of {total} evaluated (round-robin across targets); raise --max-candidates')
    d['candidates'] = [dict(rule=c['id'], route_to=c['route_to'], when=c['when'], calls_moved=s['calls_moved'],
                            simulated_units=s['simulated_units'], change_pct=s['change_pct']) for c, s in ranked[:args.top]]
    if not chosen:
        d['reasons'].append(f'no candidate rule lowers simulated units by >= {MIN_GAIN:.0%} of actual units'
                            if ranked else 'no candidate: no rule to try or no priced calls (actual units are 0)')
        return d
    policy = dict(name='recommended', rules=chosen, default=None)
    robust = _eval(train_rows, meta, mult, chosen, since, band, True)  # the robustness decision always charges the switch penalty
    in_sample = best
    gate = routing.quality_evidence(train_tasks, train_all, meta, mult, in_sample['targets'], P, args.profile)
    in_sample['quality'] = gate
    out = None
    if cut is not None:
        hold = _relevant(rows, cut)
        out = _eval(hold, meta, mult, chosen, cut, band, penalty)
        out['quality'] = dict(routing.quality_evidence(hold_tasks, [r for r in all_rows if at(r) >= cut], meta, mult, out['targets'], P, args.profile),
                              required=False)
        contradicted = [m for m, v in out['quality']['by_model'].items() if v['wilson95'] and v['wilson95'][1] < P]
        if out['calls_priced'] == 0:
            raise InputError('no priced calls in the holdout window')
        out_robust = _eval(hold, meta, mult, chosen, cut, band, True)
    d.update(policy=policy, in_sample=in_sample, out_of_sample=out)
    ok = robust['simulated_units'][2] < robust['actual_units'] and gate['gate'] == 'verified'
    if cut is not None:
        ok = ok and out_robust['simulated_units'][2] < out_robust['actual_units']
    robust_ok = ok
    if cut is not None and contradicted:
        ok = False
        d['reasons'].append(f"holdout outcomes contradict the quality target: {', '.join(contradicted)} (upper bound < {P:g} on the holdout window)")
    d['recommended'] = ok
    d['robust_high_units'] = robust['simulated_units'][2]
    d['robust_actual_units'] = robust['actual_units']
    if not ok and not (cut is not None and contradicted and robust_ok):
        d['reasons'].append('no robust saving: the high end of the token-ratio band with the switch penalty on is not below actual units'
                            + (' (in-sample or holdout)' if cut else '') + '; best candidate shown as NOT RECOMMENDED')
    return d


def _cell(x):
    return 'unknown' if x is None else f'{x:+.1f}%'


def _sim_lines(tag, s):
    return [f"{tag}: actual {s['actual_units']:,.0f} units -> {s['simulated_units'][1]:,.0f} ({_cell(s['change_pct'][1])}; "
            f"low {_cell(s['change_pct'][0])}, high {_cell(s['change_pct'][2])}); moved {s['calls_moved']:,} of {s['calls_priced']:,} calls; "
            f"switch penalty {s['switch_penalty_units']:,.0f} units"]


def render(d):
    lines = [d['label'], f"tokenscope route recommend: quality target {d['quality_target']:g}, {d['sample']}"]
    if not d['policy']:
        lines.append('no recommendation')
    else:
        lines.append('RECOMMENDED policy:' if d['recommended'] else 'NOT RECOMMENDED (best candidate):')
        for r in d['policy']['rules']:
            lines.append(f"  {r['id']}: when {json.dumps(r['when'])} -> {r['route_to']}")
        lines += _sim_lines('in-sample' if d['holdout_days'] else 'simulated', d['in_sample'])
        if d['out_of_sample']:
            lines += _sim_lines(f"OUT-OF-SAMPLE (last {d['holdout_days']:g} days)", d['out_of_sample'])
            lines.append(f"  holdout quality gate: {d['out_of_sample']['quality']['gate'].upper()} (outcomes on the holdout window only; reported, not required)")
    lines += [f'  - {r}' for r in d['reasons']]
    if d['candidates']:
        lines.append('top single-rule candidates (point units; first match wins when composed):')
        for c in d['candidates']:
            lines.append(f"  {c['rule']:<34} moved {c['calls_moved']:>6,}  {_cell(c['change_pct'][1]):>8}")
    lines.append('admissible targets: ' + (', '.join(d['admissible_targets']) or 'none'))
    if d['inadmissible_targets']:
        lines.append('inadmissible targets (recorded quality does not clear the target):')
        lines += [f"  {r['reason']}" for r in d['inadmissible_targets']]
    lines += ['caveats:'] + [f'  - {c}' for c in d['caveats']]
    return '\n'.join(lines)


def _write(path, policy, force):
    """Temp file next to the target, then os.replace (--force) or an exclusive create that never clobbers anything, not even a
    dangling symlink: a hard link, else (no link support) O_CREAT|O_EXCL. A failure leaves no temp file."""
    path = Path(path)
    if os.path.lexists(path) and not force:
        raise InputError(f'{path} exists; pass --force to overwrite')
    data = json.dumps(policy, indent=2) + '\n'
    fd, tmp = tempfile.mkstemp(dir=os.path.realpath(path.parent), prefix='.route-policy-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(data)
        if force:
            os.replace(tmp, path)
            return
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise InputError(f'{path} exists; pass --force to overwrite') from None
        except OSError:  # e.g. a filesystem without hard links
            try:
                out = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            except FileExistsError:
                raise InputError(f'{path} exists; pass --force to overwrite') from None
            try:
                with os.fdopen(out, 'w', encoding='utf-8') as f:
                    f.write(data)
            except BaseException:
                try:
                    os.unlink(path)  # we created it exclusively: never leave a truncated policy behind
                except OSError:
                    pass  # keep the original error
                raise
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def run(args):
    home = sources.hermes_home(args.home)
    try:
        mult = {**(sources.load_config(home).get('multipliers') or {}), **(args.multipliers or {})}
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0 for v in mult.values()):
            raise InputError('multipliers must be finite numbers >= 0')
        if args.max_candidates > MAX_CANDIDATES:
            raise InputError(f'--max-candidates must be <= {MAX_CANDIDATES}')
        if args.since is not None and args.results:
            raise InputError('--since filters the outcome store; it cannot be combined with --results')
        if args.write and os.path.lexists(args.write) and not args.force:
            raise InputError(f'{args.write} exists; pass --force to overwrite')
        all_rows, meta = sources.load_requests(home), sources.load_sessions(home)  # one load; profiles filter in memory
        try:
            tasks = outcomes.load_tasks(args.results, args.format) if args.results else outcomes.load_store(home, args.since)[0]
        except outcomes.NoOutcomes:
            tasks = []
    except (InputError, outcomes.InputError) as e:
        print(f'tokenscope route: {e}', file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, ValueError) as e:
        print(f'tokenscope route: could not read the ledger or state ({type(e).__name__})', file=sys.stderr)
        return 3
    try:
        d = recommend(all_rows, meta, mult, tasks, args, time.time())
        if args.write:
            if d['recommended']:
                _write(args.write, d['policy'], args.force)
            else:
                print('tokenscope route: nothing recommended, no policy file written', file=sys.stderr)
    except (InputError, outcomes.InputError, OSError) as e:
        print(f'tokenscope route: {e}', file=sys.stderr)
        return 3
    print(json.dumps(d, indent=2) if args.json else render(d))
    return 0
