"""today / week summary, context meter and digest metrics. Report-only; weighted numbers are proxy, not billing."""

import datetime
import time
from collections import defaultdict

from .attrib import _weighted_total, pct_text, projects_report, tools_report, used_text, waste_report, windows_report
from .diagnose import DEFAULT_WEIGHTS, LABEL, usage_known
from .diagnose import weighted as _weighted
from .sources import (latest_main, latest_main_by_profile, ledger_start, load_config, load_requests, load_sessions,
                      load_tool_results, sid8)

CAP = 160_000  # default reference size for the meter; set `cap` in <home>/tokenscope/alert-settings.json
SOON, NOW = 120_000, 150_000
STALE_S = 6 * 3600  # a chat whose last call is older than this is 'idle': shown dimmed, never hot, never recommended


def _shares(d, top):
    total = sum(d.values()) or 1
    return [(k, round(100 * v / total)) for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:top]]


def _weigh(rows, meta, multipliers=None):
    by = dict(model=defaultdict(float), profile=defaultdict(float))
    for r in rows:
        if not usage_known(r):  # unknown is not zero: left out here, counted by the caller
            continue
        w = _weighted_total(r, DEFAULT_WEIGHTS, multipliers, meta)
        by['model'][r['model'] or (meta.get(r['session_id']) or {}).get('model') or 'unknown'] += w
        by['profile'][r['profile']] += w
    return by


def calendar_bounds(days, now):
    """(start of this local calendar day/week, start of the previous one). Week starts Monday, local time."""
    d = datetime.datetime.fromtimestamp(now)
    day = d.replace(hour=0, minute=0, second=0, microsecond=0)
    if days > 1:
        day -= datetime.timedelta(days=d.weekday())
    return day.timestamp(), (day - datetime.timedelta(days=7 if days > 1 else 1)).timestamp()


def build(home, only=None, days=1, now=None, home_dir=None, calendar=False, multipliers=None, light=False, scope_sessions=False):
    now = now or time.time()
    cfg = load_config(home)
    mult = {**(cfg.get('multipliers') or {}), **(multipliers or {})}  # explicit multipliers win over limits.json
    if calendar:  # local calendar day/week so far vs the same elapsed span of the previous one
        start, pstart = calendar_bounds(days, now)
        pend = pstart + (now - start)
    else:
        start, pstart, pend = now - days * 86400, now - 2 * days * 86400, now - days * 86400
    rows = load_requests(home, only, since=pstart)
    cur = [r for r in rows if r['started_at'] > start]
    prev = [r for r in rows if pstart <= r['started_at'] <= pend and r['started_at'] <= start]
    meta = load_sessions(home, only if scope_sessions else None)  # scope_sessions: session metadata stays inside `only`
    results = [] if light else load_tool_results(home, only, since=start)  # light: the caller wants no tools/waste
    by = _weigh(cur, meta, mult)
    proj = projects_report(cur, meta, home_dir=home_dir, top=4, multipliers=mult)  # one extra row only tells us the list was cut
    tools = dict(tools=[]) if light else tools_report(results, top=3)
    waste = dict(findings=[]) if light else waste_report(cur, results)
    total = sum(by['model'].values())
    ptotal = sum(_weighted_total(r, DEFAULT_WEIGHTS, mult, meta) for r in prev if usage_known(r))
    unknown, punknown = sum(not usage_known(r) for r in cur), sum(not usage_known(r) for r in prev)
    return dict(label=LABEL, days=days, calendar=calendar, calls=len(cur),
                weighted=None if cur and unknown == len(cur) else round(total),  # all calls unknown: unknown, not 0
                unknown_usage_calls=unknown, prev_unknown_usage_calls=punknown,
                prev_weighted=round(ptotal) if prev and punknown < len(prev) else None,
                # a change computed over partly unknown periods could be an artefact of what went unreported
                change_pct=round(100 * (total - ptotal) / ptotal) if ptotal and not unknown and not punknown else None,
                by_model=_shares(by['model'], 3), by_profile=_shares(by['profile'], 3),
                by_project=[(p['project'], p['weighted']) for p in proj['projects'][:3] if p['weighted'] is not None],
                truncated=dict(by_model=len(by['model']) > 3, by_profile=len(by['profile']) > 3, by_project=len(proj['projects']) > 3),
                tools=tools['tools'], waste=waste['findings'],
                top_context=max((prompt_size(r) for r in cur if r['kind'] == 'main'), default=0),
                windows=[] if light else windows_report(load_requests(home, only, since=now - 7 * 86400), now,
                                                        multipliers=mult, meta=meta, route_limits=cfg.get('routes'))['routes'])


def first_action(d):
    """One rule-based line; ranks candidate fixes by token volume (not dollars)."""
    best = max(d['waste'], key=lambda f: f['tokens'], default=None)
    if best:
        return f"{best['kind'].replace('_', ' ')} ({best['tokens']:,} tokens, worst: {best['worst']}): {best['fix']}"
    if d['by_model'] and d['by_model'][0][1] >= 50:  # usage share alone is no evidence for a model change (optimise R05)
        model, pct = d['by_model'][0]
        return (f'{model} is {pct}% of weighted use; usage share alone does not justify a model change '
                '(record outcomes, then run `tokenscope optimise`)')
    return 'no waste finding in this period; nothing to change first'


def render(d, name):
    f = lambda xs: ', '.join(f'{k} {v}%' for k, v in xs) or 'n/a'
    span = ('this local day so far' if d['days'] == 1 else 'this local week so far (Mon start)') if d.get('calendar') else f"last {d['days']}d"
    chg = (f"{d['change_pct']:+d}% vs same span of previous period" if d.get('calendar') else
           f"{d['change_pct']:+d}% vs previous {d['days']}d") if d['change_pct'] is not None else (
        'no change figure: some calls have unknown usage' if d.get('unknown_usage_calls') or d.get('prev_unknown_usage_calls')
        else 'no previous period')
    wt = 'unknown' if d['weighted'] is None else f"{d['weighted']:,}"
    lines = [f"tokenscope {name}: {span}, {d['calls']:,} calls, {wt} weighted units"
             + (f" ({d['unknown_usage_calls']:,} calls with unknown usage left out)" if d.get('unknown_usage_calls') else '')
             + " "
             f"({d['label']}), {chg}",
             f"model:   {f(d['by_model'])}", f"profile: {f(d['by_profile'])}",
             f"project: {f([(k, round(100 * v / (d['weighted'] or 1))) for k, v in d['by_project']])}",
             'tool re-read (est. tokens): ' + (', '.join(f"{t['tool']} {t['reread_tokens']:,}" for t in d['tools']) or 'n/a')]
    lines += [f"waste:   {w['kind']} x{w['count']} = {w['tokens']:,} tokens" for w in d['waste'][:3]] or ['waste:   none found']
    for route, w in d['windows'].items():
        if all(w[k]['limit'] == 'unknown' for k in ('5h', 'week')):  # no known limit: no budget text, show use vs own 7d peak
            def peak(k):  # peak_in_data is the highest rolling window total inside the loaded 7-day data, not an all-time peak
                return 'no peak data' if w[k]['pct_of_peak'] == 'unknown' else f"{pct_text(w[k], 'pct_of_peak')} of its peak {k} total in the last 7d of data"
            # only 7 days are loaded, so the rolling-week peak is that same week: no peak comparison is claimed for it
            lines.append(f"window:  {route}: 5h {used_text(w['5h'])} = {peak('5h')}, "
                         f"week {used_text(w['week'])} (only 7d of data loaded: no weekly peak comparison) (limits unknown)")
            continue
        lines.append(f"window:  {route}: 5h {used_text(w['5h'])} (limit {w['5h']['limit']}), "
                     f"week {used_text(w['week'])} (limit {w['week']['limit']}); "
                     f"background budget used 5h {pct_text(w['5h'], 'background_budget_pct')} "
                     f"week {pct_text(w['week'], 'background_budget_pct')}")
    lines.append('FIRST: ' + first_action(d))
    return '\n'.join(lines)


def prompt_size(row):
    """Total prompt tokens of one call. The ledger's input_tokens is already uncached + cache_read + cache_write
    (core._usage), so this is NOT the uncached part; adding the cache columns again would double-count."""
    return row['input_tokens'] or 0


def limits(home):
    """Meter cap and hand-off thresholds: the root's alert-settings.json (`tokenscope alert --cap/--soon/--now`),
    else the defaults above."""
    from pathlib import Path

    from .alert import settings  # lazy: alert imports this module

    s = settings(Path(home) / 'tokenscope')
    return dict(cap=s['cap'], soon=s['soon'], now=s['now'])


def ctx_status(tokens, lim=None):
    lim = lim or dict(soon=SOON, now=NOW)
    return 'handoff now' if tokens >= lim['now'] else 'handoff soon' if tokens >= lim['soon'] else 'ok'


def _chat(row, now=None, lim=None):
    lim = lim or dict(cap=CAP, soon=SOON, now=NOW)
    ctx, cap = prompt_size(row), lim['cap']
    out = dict(status=ctx_status(ctx, lim), context_tokens=ctx, cap=cap, pct=round(100 * ctx / cap), session=sid8(row['session_id']),
               profile=row['profile'], started_at=row['started_at'])
    if now is not None:
        out['age_s'] = max(0, round(now - row['started_at']))
        if out['age_s'] > STALE_S:
            out['status'] = 'idle'
    return out


def context_meter(home, only=None):
    """Latest main call across profiles (or only those named), newest by started_at."""
    last, lim = latest_main(home, only), limits(home)
    if not last:
        return dict(status='unknown', context_tokens=None, cap=lim['cap'], pct=None, session=None)
    return _chat(last, lim=lim)


def context_chats(home, only=None, now=None, limit=3):
    """Most recent main chat of each profile, at most `limit`. Fresh chats come first (the `default` profile, the hub
    chat, pinned first and flagged main=True, then by recency); idle chats (last call > STALE_S ago, status 'idle')
    follow, so an old chat never leads. Session ids are sid8 only."""
    now = now or time.time()
    lim = limits(home)
    chats = [dict(_chat(r, now, lim), main=r['profile'] == 'default') for r in latest_main_by_profile(home, only)]
    chats.sort(key=lambda c: (c['status'] == 'idle', not c['main'], -c['started_at']))
    return chats[:limit]


def digest_metrics(home, only, days, now):
    """Pinned-baseline metrics: same definitions every run so before/after diffs are comparable."""
    # full local calendar days only: the last `days` days ending at local midnight today (today is partial, excluded)
    end_day = datetime.datetime.fromtimestamp(now).date()
    first = end_day - datetime.timedelta(days=days)
    start = datetime.datetime.combine(first, datetime.time()).timestamp()
    end = datetime.datetime.combine(end_day, datetime.time()).timestamp()
    rows = [r for r in load_requests(home, only, since=start) if r['started_at'] < end]
    day, day_calls = defaultdict(float), defaultdict(int)
    prof = defaultdict(lambda: dict(weighted=0.0, calls=0, unknown_usage_calls=0))
    for r in rows:
        d = datetime.datetime.fromtimestamp(r['started_at']).date()
        day_calls[d] += 1
        prof[r['profile']]['calls'] += 1
        if not usage_known(r):  # unknown is not zero: counted, never summed as 0
            prof[r['profile']]['unknown_usage_calls'] += 1
            continue
        w = sum(_weighted(r, DEFAULT_WEIGHTS).values())
        day[d] += w
        prof[r['profile']]['weighted'] += w
    # a day (or profile) with calls but none of known usage is None; a day with no calls is 0 only when the ledger
    # covers it (on or after the local day of the ledger's first row), else None: not covered is unknown, not zero.
    # Coverage is ledger-wide (earliest row across the selected profiles), as in breakdown.trend_report.
    covered_from = ledger_start(home, only)
    first_covered = None if covered_from is None else datetime.datetime.fromtimestamp(covered_from).date()
    daily, uncovered = [], 0
    for i in range(days):
        d = first + datetime.timedelta(days=i)
        if d in day:
            daily.append(day[d])
        elif day_calls.get(d):
            daily.append(None)
        elif first_covered is None or d < first_covered:
            daily.append(None)
            uncovered += 1
        else:
            daily.append(0.0)
    known = [x for x in daily if x is not None]
    unknown_usage_calls = sum(v['unknown_usage_calls'] for v in prof.values())
    rnd = lambda f, xs: round(f(xs)) if xs else None
    return dict(label=LABEL, multipliers='none (default weights only)', start=start, end=end, days=days, calls=len(rows),
                unknown_usage_calls=unknown_usage_calls, uncovered_days=uncovered,
                weighted=None if not known or (rows and len(rows) == unknown_usage_calls) else round(sum(known)),
                daily_min=rnd(min, known), daily_max=rnd(max, known),
                profiles={k: dict(weighted=None if v['unknown_usage_calls'] == v['calls'] else round(v['weighted']),
                                  calls=v['calls'], unknown_usage_calls=v['unknown_usage_calls'])
                          for k, v in sorted(prof.items())})


def diff_metrics(base, cur):
    """Compare weighted units per covered day over the profile set present in both; report interval of the baseline
    days. Days the ledger did not cover are unknown: they are left out of the per-day average, and the change figure
    is None when either side has any (baselines pinned before uncovered_days existed count as fully covered)."""
    both = set(base['profiles']) & set(cur['profiles'])
    common = sorted(p for p in both if base['profiles'][p]['weighted'] is not None and cur['profiles'][p]['weighted'] is not None)
    ub, uc = base.get('uncovered_days', 0), cur.get('uncovered_days', 0)
    nb, nc = base['days'] - ub, cur['days'] - uc
    b = sum(base['profiles'][p]['weighted'] for p in common) / nb if nb else None
    c = sum(cur['profiles'][p]['weighted'] for p in common) / nc if nc else None
    return dict(common_profiles=len(common), excluded=sorted(set(base['profiles']) ^ set(cur['profiles'])),
                unknown_usage_profiles=sorted(both - set(common)), uncovered_days=[ub, uc],
                baseline_per_day=None if b is None else round(b), current_per_day=None if c is None else round(c),
                change_pct=round(100 * (c - b) / b) if b and c is not None and not ub and not uc else None,
                baseline_daily_range=[base['daily_min'], base['daily_max']],
                current_daily_range=[cur['daily_min'], cur['daily_max']])
