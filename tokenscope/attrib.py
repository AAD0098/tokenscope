"""Read-side attribution: tools, projects/delegation trees, waste, subscription windows. Estimates, not billing."""

from collections import defaultdict
from pathlib import Path

from .diagnose import DEFAULT_WEIGHTS, LABEL, _bucket, _multiplier, usage_known
from .diagnose import weighted as _weighted
from .sources import READ_TOOLS, sid8

TOOL_NOTE = ('result tokens = chars/4 (estimate); re-read = result tokens x later assistant turns, counted only up to '
             'a detected compression summary; where none is detectable it is an upper bound')
NO_PROJECT = 'no project (home folder)'
SHELL_TOOLS = frozenset({'terminal', 'Bash', 'PowerShell'})  # Hermes / Claude Code shell tools: report command families
# READ_TOOLS (whole-file reads: repeated reads of one path are waste) lives in sources; re-exported here.


def tool_group(name):
    """mcp__server__tool -> 'mcp:server'; everything else keeps its tool name."""
    parts = name.split('__')
    return f'mcp:{parts[1]}' if name.startswith('mcp__') and len(parts) > 2 else name


def tools_report(results, top=10):
    agg = defaultdict(lambda: dict(calls=0, result_tokens=0, reread_tokens=0, max_result_tokens=0, upper_bound_calls=0))
    for r in results:
        a, t = agg[tool_group(r['tool'])], r['chars'] // 4
        a['calls'] += 1
        a['result_tokens'] += t
        a['reread_tokens'] += t * r['later_calls']
        a['upper_bound_calls'] += not r.get('bounded')
        a['max_result_tokens'] = max(a['max_result_tokens'], t)
    fam = defaultdict(lambda: dict(calls=0, result_tokens=0, reread_tokens=0, upper_bound_calls=0))
    for r in results:
        if r['tool'] in SHELL_TOOLS:
            f, t = fam[r.get('family') or 'other'], r['chars'] // 4
            f['calls'] += 1
            f['result_tokens'] += t
            f['reread_tokens'] += t * r['later_calls']
            f['upper_bound_calls'] += not r.get('bounded')
    ranked = sorted(agg.items(), key=lambda kv: -kv[1]['reread_tokens'])
    cce_terminal, cce_mcp = fam['cce']['calls'] if 'cce' in fam else 0, agg['mcp:cce']['calls'] if 'mcp:cce' in agg else 0
    return {'cce_calls': cce_terminal + cce_mcp, 'cce_calls_terminal': cce_terminal, 'cce_calls_mcp': cce_mcp,
            'terminal_families': [dict(family=k, **v) for k, v in sorted(fam.items(), key=lambda kv: -kv[1]['reread_tokens'])[:15]],
            'terminal_note': 'family = command word from a fixed allow-list, else other (after cd, VAR=, wrapper commands such as env, bash -c); arguments are never stored',
            'note': TOOL_NOTE, 'tool_results': len(results), 'bounded_results': sum(bool(r.get('bounded')) for r in results), 'tools': [dict(tool=k, **v) for k, v in ranked[:top]]}


def _weighted_total(row, weights, multipliers=None, meta=None):
    """Weighted units of one ledger row; model (ledger, else state.db session) picks the multiplier."""
    model = row.get('model') or ((meta or {}).get(row.get('session_id')) or {}).get('model')
    return sum(_weighted(row, weights, _multiplier(model, multipliers)).values())


def weighted_or_none(row, weights, multipliers=None, meta=None):
    """_weighted_total, or None when diagnose.usage_known says the row's usage is unknown."""
    return _weighted_total(row, weights, multipliers, meta) if usage_known(row) else None


def project_key(meta, home_dir):
    if meta is None:
        return 'unmatched (session not in state.db)'
    if meta['root']:
        return (Path(meta['root'].replace('\\', '/')).name or meta['root']).lower()
    cwd = (meta['cwd'] or '').replace('\\', '/').rstrip('/').lower()
    if not cwd or cwd == str(home_dir).replace('\\', '/').rstrip('/').lower():
        return NO_PROJECT
    return Path(cwd).name


def _root(sid, meta):
    seen = set()
    while sid not in seen and meta.get(sid) and meta[sid]['parent']:
        seen.add(sid)
        sid = meta[sid]['parent']
    return sid


def projects_report(rows, meta, weights=None, home_dir=None, top=8, multipliers=None):
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    home_dir = home_dir or Path.home()
    # unknown is not zero: only rows with known usage are summed; the others are counted and reported, and a project
    # or tree with no known row has weighted/raw_tokens None
    per_session = defaultdict(lambda: [0, 0.0, 0, 0])  # raw, weighted, known rows, unknown rows
    for r in rows:
        if r['session_id']:
            s = per_session[r['session_id']]
            if usage_known(r):
                s[0] += r['input_tokens'] + r['output_tokens']
                s[1] += _weighted_total(r, weights, multipliers, meta)
                s[2] += 1
            else:
                s[3] += 1
    new = lambda **kw: dict(sessions=0, raw_tokens=0, weighted=0.0, known_rows=0, unknown_usage_rows=0, **kw)
    proj, trees = defaultdict(new), {}
    for sid, (raw, w, known, unknown) in per_session.items():
        for d in (proj[project_key(meta.get(sid), home_dir)], trees.setdefault(_root(sid, meta), new(children=0))):
            d['sessions'] += 1
            d['raw_tokens'] += raw
            d['weighted'] += w
            d['known_rows'] += known
            d['unknown_usage_rows'] += unknown
    for root, t in trees.items():
        t['children'] = t['sessions'] - (root in per_session)

    def fmt(d):
        out = {k: round(v) if isinstance(v, float) else v for k, v in d.items() if k != 'known_rows'}
        if not d['known_rows']:
            out['raw_tokens'] = out['weighted'] = None
        return out

    key = lambda kv: -kv[1]['weighted']  # an all-unknown entry sums 0.0 here only for ordering; fmt reports it as None
    unmatched = proj.get('unmatched (session not in state.db)', {}).get('sessions', 0)
    return {'label': LABEL, 'unmatched_sessions': unmatched,
            'unknown_usage_rows': sum(s[3] for s in per_session.values()),
            'projects': [dict(project=k, **fmt(v)) for k, v in sorted(proj.items(), key=key)[:top]],
            'delegation_trees': [dict(tree=sid8(k), **fmt(v)) for k, v in
                                 sorted(trees.items(), key=key)[:top] if v['sessions'] > 1]}


HEURISTIC_NOTE = ('unreferenced large results are a heuristic: no later assistant text or tool arguments in the session '
                  'shared a file name or id-like token with the result; results without such tokens are not judged')


# the only ledger columns waste_report reads: callers can load just these (sources.load_requests(columns=...))
WASTE_COLUMNS = ('kind', 'session_id', 'cache_write_tokens', 'started_at', 'ended_at')


def waste_report(rows, results, threshold_tokens=20_000, rebuild_min=30_000):
    findings = []
    reads = defaultdict(list)
    for r in results:
        if r['tool'] in READ_TOOLS and r['path']:
            reads[(r['session'], r['path'])].append(r['chars'] // 4)
    rep = [(Path(p).name, len(v), sum(v[1:])) for (_, p), v in reads.items() if len(v) > 1]
    if rep:
        worst = max(rep, key=lambda x: x[2])
        findings.append(dict(kind='repeated_file_reads', count=len(rep), tokens=sum(x[2] for x in rep),
                             worst=f'{worst[0]} x{worst[1]}', fix='re-use earlier read / grep the needed lines instead of re-reading'))
    big = [r for r in results if r['chars'] // 4 >= threshold_tokens]  # same >= as the unreferenced heuristic
    if big:
        by = defaultdict(int)
        for r in big:
            by[tool_group(r['tool'])] += r['chars'] // 4
        findings.append(dict(kind=f'results_over_{threshold_tokens // 1000}k_tokens', count=len(big),
                             tokens=sum(by.values()), worst=max(by, key=by.get),
                             fix='limit/paginate output (head, grep, offsets) before it enters context'))
    unref = [r for r in big if r.get('unreferenced')]
    if unref:
        by = defaultdict(int)
        for r in unref:
            by[tool_group(r['tool'])] += r['chars'] // 4
        findings.append(dict(kind='unreferenced_large_results_heuristic', count=len(unref), tokens=sum(by.values()),
                             worst=max(by, key=by.get), heuristic=True,
                             fix='do not fetch whole large outputs speculatively; narrow the query first'))
    idle = defaultdict(lambda: [0, 0])
    sessions = defaultdict(list)
    for r in rows:
        if r['kind'] == 'main' and r['session_id']:
            sessions[r['session_id']].append(r)
    for calls in sessions.values():
        for a, b in zip(calls, calls[1:]):
            if (b['cache_write_tokens'] or 0) >= rebuild_min and a['ended_at'] and b['started_at']:
                gap = _bucket(b['started_at'] - a['ended_at'])
                if gap != '<=5min':
                    idle[gap][0] += 1
                    idle[gap][1] += b['cache_write_tokens']
    if idle:
        findings.append(dict(kind='idle_gap_cache_rebuilds', count=sum(v[0] for v in idle.values()),
                             tokens=sum(v[1] for v in idle.values()), worst=max(idle, key=lambda k: idle[k][1]),
                             fix='hand off / batch work so the session does not sit idle past the cache lifetime'))
    findings.sort(key=lambda f: -f['tokens'])
    return {'findings': findings,
            'heuristic_note': HEURISTIC_NOTE}


def used_text(w):
    """A window's `used` for text output: 'unknown', 'at least N' (some calls left out) or 'N'."""
    return 'unknown' if w['used'] is None else ('at least ' if w.get('lower_bound') else '') + f"{w['used']:,}"


def pct_text(w, key):
    """A percentage of a window: 'unknown' as is, 'at least N%' when the used total is a lower bound."""
    v = w[key]
    return 'unknown' if v == 'unknown' else ('at least ' if w.get('lower_bound') else '') + f'{v}%'


def windows_report(rows, now, limits=None, reserve=0.25, weights=None, multipliers=None, meta=None, route_limits=None):
    """Weighted units in rolling 5h / 7d windows per route (ledger provider). Account is not recorded.
    limits: {'5h': units, 'week': units} for every route (CLI); route_limits: {route: {...}} (config file) is the
    fallback; absent => unknown (never guessed)."""
    weights, limits, route_limits = {**DEFAULT_WEIGHTS, **(weights or {})}, limits or {}, route_limits or {}
    spans, out = {'5h': 5 * 3600, 'week': 7 * 86400}, {}
    for route in sorted({r['provider'] or 'unknown' for r in rows}):
        mine = [r for r in rows if (r['provider'] or 'unknown') == route and r['started_at']]
        # unknown is not zero: rows with unknown usage are left out of every sum and counted per window
        pts = [(r['started_at'], _weighted_total(r, weights, multipliers, meta)) for r in mine if usage_known(r)]
        unknown_ts = [r['started_at'] for r in mine if not usage_known(r)]
        entry = {}
        for name, span in spans.items():
            known = [w for t, w in pts if now - span < t <= now]
            left_out = sum(now - span < t <= now for t in unknown_ts)
            used = None if left_out and not known else sum(known)  # only unknown calls: unknown, never 0
            peak, lo, cur = 0.0, 0, 0.0
            for hi, (t, w) in enumerate(pts):
                cur += w
                while pts[lo][0] <= t - span:
                    cur -= pts[lo][1]
                    lo += 1
                peak = max(peak, cur)
            lim = limits.get(name) or (route_limits.get(route) or {}).get(name)
            ok = used is not None
            entry[name] = dict(used=round(used) if ok else None, unknown_usage_calls=left_out, lower_bound=bool(known and left_out),
                               # no known call in the loaded data but unknown ones: the peak is unknown, not 0
                               peak_in_data=None if not pts and unknown_ts else round(peak), limit=lim if lim else 'unknown',
                               pct_of_peak=round(100 * used / peak, 1) if ok and peak else 'unknown',
                               pct_of_limit=round(100 * used / lim, 1) if ok and lim else 'unknown',
                               background_budget_pct=round(100 * used / (lim * (1 - reserve)), 1) if ok and lim else 'unknown')
        out[route] = entry
    return {'label': LABEL, 'interactive_reserve': reserve, 'routes': out}
