"""Offline counterfactual simulator over real ledgers + state.db. SIMULATION, proxy not billing; no model calls.

Per session, the ledger's per-call prompt sizes are replayed with one policy applied. Each simulated call keeps the
real uncached part, real output and (at most) the real cache write; what the policy removes comes out of the cache
read, except at the call where a removed result first appeared (it comes out of that call's cache write).
Assumptions bias toward lower simulated use (upper bound on savings): no cache-prefix invalidation, no quality loss, no re-summarising cost.
"""

from collections import defaultdict
from statistics import median

from .attrib import _weighted_total
from .diagnose import DEFAULT_WEIGHTS, _multiplier, usage_known

BASE_CUTS = (5_000, 10_000, 15_000)
CAPS, CLIPS, MASKS = (60_000, 80_000, 100_000, 120_000), (2_000, 5_000, 10_000, 20_000), (5, 10, 20)
IDLE_GAP, REBUILD_MIN, STUB, ONE_M_CAP = 3600, 30_000, 50, 160_000
LABEL = 'SIMULATION, upper bound, proxy not billing'


def _n(r, k):
    return r.get(k) or 0


def _session(calls, events, cap=None, idle=False, summary=4000, rewrite_base=False):
    """calls: one session's main calls by time. events: [(call index, tokens removed, fresh)] (fresh = the result's
    first call, so it comes out of that call's cache write). Returns [(sim call row, extra output tokens)]."""
    base = min(_n(c, 'input_tokens') for c in calls)
    cum, fresh = defaultdict(int), defaultdict(int)
    for i, tok, f in events:
        cum[i] += tok
        fresh[i] += tok if f else 0
    out, offset, run = [], 0, 0
    for k, c in enumerate(calls):
        P, R, W = _n(c, 'input_tokens'), _n(c, 'cached_input_tokens'), _n(c, 'cache_write_tokens')
        U, run = max(P - R - W, 0), run + cum[k]
        pn = max(P - run - offset, 0)
        gap = k and ((c['started_at'] or 0) - (calls[k - 1]['ended_at'] or calls[k - 1]['started_at'] or 0))
        rebuilt = idle and gap > IDLE_GAP and W >= REBUILD_MIN
        reset = base + summary < pn and ((cap and pn > cap) or rebuilt)
        if reset:
            offset, pn = P - run - (base + summary), base + summary
            u = min(U, pn)
            r = 0 if rebuilt or rewrite_base else min(base, pn - u)  # compression keeps the system-prompt prefix cached; idle expired it
            out.append((dict(c, input_tokens=pn, cached_input_tokens=r, cache_write_tokens=pn - u - r), summary))
        else:
            u = min(U, pn)
            w = min(max(W - fresh[k], 0), pn - u)
            out.append((dict(c, input_tokens=pn, cached_input_tokens=pn - u - w, cache_write_tokens=w), 0))
    return out


def _delta(sessions, results, weights, mult, meta, refetch, summary, **policy):
    """{profile: weighted-unit change vs actual} (negative = saving), refetch penalty included."""
    clip, mask, only = policy.pop('clip', None), policy.pop('mask', None), policy.pop('only', None)
    by = defaultdict(float)
    for sid, calls in sessions.items():
        starts = [c['started_at'] or 0 for c in calls]
        events, pen = [], []
        for r in results.get(sid, ()):
            t = (r['chars'] or 0) // 4
            j = next((i for i, s in enumerate(starts) if s > (r['ts'] or 0)), None)
            if j is None or (only and r['tool'] != only):
                continue
            if clip and t > clip:
                events.append((j, t - clip, True)), pen.append((j, t - clip))
            elif mask and t > STUB and j + mask < len(calls):
                events.append((j + mask, t - STUB, False)), pen.append((j + mask, t - STUB))
        sim = _session(calls, events, summary=summary, **policy)
        for c, (s, extra) in zip(calls, sim):
            by[c['profile']] += (_weighted_total(dict(s, output_tokens=_n(s, 'output_tokens') + extra), weights, mult, meta)
                                 - _weighted_total(c, weights, mult, meta))
        for j, x in pen:  # a share of clipped results is fetched again: one cache write + one later read
            m = calls[j]['model'] or (meta.get(sid) or {}).get('model')
            by[calls[j]['profile']] += x * refetch * (weights['cache_write'] + weights['cache_read']) * _multiplier(m, mult)
    return by


def whatif(rows, results, meta, days, weights=None, multipliers=None, summary=4000, refetch=0.10, rewrite_base=False):
    """Unknown usage is never summed as 0: a row whose usage is unknown (diagnose.usage_known) is left out and counted,
    and a main session with any such call is left out whole (the replay needs every prompt size in order). A profile
    with no row left has weighted units None (unknown)."""
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    profiles = {r['profile'] for r in rows}
    unknown = [r for r in rows if not usage_known(r)]
    lost = [r for r in unknown if r['kind'] == 'main' and r['session_id']]
    gone = {r['session_id'] for r in lost}
    kept = [r for r in rows if usage_known(r) and not (r['kind'] == 'main' and r['session_id'] in gone)]
    left_out = dict(unknown_usage_rows=len(unknown), unknown_usage_sessions=len(gone),
                    known_rows_in_those_sessions=len(rows) - len(unknown) - len(kept),
                    session_profiles=sorted({r['profile'] for r in lost}))
    rows = kept
    mains = defaultdict(list)
    for r in rows:
        if r['kind'] == 'main' and r['session_id']:
            mains[r['session_id']].append(r)
    for calls in mains.values():  # _session and the result alignment assume time order
        calls.sort(key=lambda c: c['started_at'] or 0)
    res = defaultdict(list)
    for r in results:
        res[r['session']].append(r)
    base = defaultdict(float)
    for r in rows:
        base[r['profile']] += _weighted_total(r, weights, multipliers, meta)
    pol = [(f'compress at {c // 1000}K', dict(cap=c)) for c in CAPS]
    pol += [(f'clip results to {k // 1000}K', dict(clip=k)) for k in CLIPS]
    pol += [(f'mask results older than {m} turns', dict(mask=m)) for m in MASKS]
    pol += [('hand off after >1h idle rebuild', dict(idle=True))]
    pol += [(f'clip terminal only to {k // 1000}K', dict(clip=k, only='terminal')) for k in CLIPS]
    out = []
    for name, kw in pol:
        d = _delta(mains, res, weights, multipliers, meta, refetch, summary, rewrite_base=rewrite_base, **kw)
        out.append(dict(policy=name, by_profile={p: round(d.get(p, 0)) if p in base else None for p in sorted(profiles)},
                        total=round(sum(d.values())) if base else None))
    one_m = defaultdict(float)
    for sid, calls in mains.items():
        model = (meta.get(sid) or {}).get('model') or calls[0]['model'] or ''
        if '[1m]' in model.lower() and max(_n(c, 'input_tokens') for c in calls) < ONE_M_CAP:
            for c in calls:
                one_m[c['profile']] += _weighted_total(c, weights, multipliers, meta)
    bases, cut = defaultdict(list), defaultdict(lambda: defaultdict(float))
    for sid, calls in mains.items():
        p = calls[0]['profile']
        bases[p].append(min(_n(c, 'cached_input_tokens') + _n(c, 'cache_write_tokens') for c in calls[:5]))
        for c in calls:
            m = _multiplier(c['model'] or (meta.get(sid) or {}).get('model'), multipliers)
            for x in BASE_CUTS:  # the reduced tokens are priced as cache read; nothing else is charged (upper bound)
                cut[p][x] -= min(x, _n(c, 'cached_input_tokens')) * weights['cache_read'] * m
    base_prompt = {p: dict(sessions=len(v), median_base=round(median(v)), delta={str(x): round(cut[p][x]) for x in BASE_CUTS})
                   for p, v in sorted(bases.items())}
    return dict(label=LABEL, days=days, base_prompt=base_prompt, summary_tokens=summary, refetch_share=refetch,
                assumptions=(f'compress/idle reset context to session base + {summary:,}-token summary (summary written once; base '
                             f'{"rewritten too" if rewrite_base else "stays cached for compress, rewritten after idle"}; summary output charged); '
                             f'clip/mask refetch penalty = {refetch:.0%} of removed tokens written + read once; no cache-prefix '
                             'invalidation or quality effect modelled (biases toward lower simulated use); only main calls change'),
                baseline=dict(by_profile={p: round(base[p]) if p in base else None for p in sorted(profiles)},
                              total=round(sum(base.values())) if base else None),
                left_out=left_out,
                policies=out,
                one_m_below_160k=dict(by_profile={p: round(v) for p, v in sorted(one_m.items())}, total=round(sum(one_m.values()))))


def render(d):
    profs, tot = list(d['baseline']['by_profile']), d['baseline']['total']
    pct = lambda v, b: 'unknown' if v is None or b is None else f'{100 * v / b:+.1f}%' if b else 'n/a'
    num = lambda v: 'unknown' if v is None else f'{v:,}'
    lo = d['left_out']
    lines = [f"tokenscope whatif: last {d['days']}d, weighted-unit change vs actual ({d['label']})", 'assumptions: ' + d['assumptions'],
             f"baseline weighted units: total {num(d['baseline']['total'])}; " +
             ', '.join(f"{p} {num(v)}" for p, v in d['baseline']['by_profile'].items())]
    if lo['unknown_usage_rows']:
        lines.append(f"left out: {lo['unknown_usage_rows']:,} calls with unknown usage, never counted as 0; "
                     f"{lo['unknown_usage_sessions']:,} main sessions with such a call left out whole "
                     f"(+{lo['known_rows_in_those_sessions']:,} known calls"
                     + (f"; profiles {', '.join(lo['session_profiles'])}: partial" if lo['session_profiles'] else '') + ')')
    lines.append(f"{'policy':<34}{'total':>14}{'%':>8}  by profile (%)")
    for p in d['policies']:
        lines.append(f"{p['policy']:<34}{'unknown' if p['total'] is None else format(p['total'], '+,'):>14}{pct(p['total'], tot):>8}  " +
                     ' '.join(f"{n[:6]} {pct(p['by_profile'][n], d['baseline']['by_profile'][n])}" for n in profs))
    m = d['one_m_below_160k']
    share = f'{100 * m["total"] / tot:.1f}%' if tot else 'unknown' if tot is None else 'n/a'
    lines.append(f"1M-variant sessions that never exceeded 160K: {m['total']:,} weighted units ({share} of total; "
                 'standard-model candidates, no price claim) ' + ', '.join(f"{p} {v:,}" for p, v in m['by_profile'].items()))
    lines.append('(g) smaller base prompt, UPPER BOUND: every main call reads X fewer cache-read tokens (priced as cache read, nothing else charged)')
    lines.append(f"{'profile':<24}{'sessions':>9}{'median base':>12}" + ''.join(f'{x // 1000}K %'.rjust(10) for x in BASE_CUTS))
    for p, b in sorted(d['base_prompt'].items(), key=lambda kv: -d['baseline']['by_profile'].get(kv[0], 0))[:8]:
        pb = d['baseline']['by_profile'].get(p) or 1
        lines.append(f"{p[:23]:<24}{b['sessions']:>9}{b['median_base']:>12,}" + ''.join(f"{100 * b['delta'][str(x)] / pb:>+10.1f}" for x in BASE_CUTS))
    lines.append('(h) 1M-variant sessions that never exceeded 160K, per profile (weighted units, % of profile; no price claim)')
    for p, v in sorted(m['by_profile'].items(), key=lambda kv: -kv[1])[:8]:
        lines.append(f"{p[:23]:<24}{v:>12,}{100 * v / (d['baseline']['by_profile'].get(p) or 1):>8.1f}%")
    return '\n'.join(lines)
