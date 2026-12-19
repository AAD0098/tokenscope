"""JSON payloads for the dashboard tab. Pure functions over the read-only loaders; aggregates only (no prompts,
replies, arguments or raw session IDs). Weighted units are proxy, not billing; no savings or dollar claims."""

import time

from . import attrib, breakdown, sources, summary
from .diagnose import DEFAULT_WEIGHTS, LABEL

MAX_RECS = 5
TOP_SESSIONS = 10


def _only(only):
    return list(only) if only else None


def clamp_days(days):
    """1..90; 0 and negatives are 1, never the default."""
    return max(1, min(int(days), 90))


def to_100(rows, truncated=False):
    """Top-N shares [[name, pct]] -> rows that total 100. Only when rows were really cut off (`truncated`) is the
    remainder an 'other' row; otherwise rounding drift (+-1..2) is absorbed by the largest row. No weight at all
    (sum 0) or no rows stays as is, never 'other 100%'."""
    rows = [list(r) for r in rows]
    rest = 100 - sum(p for _, p in rows)
    if not rows or not sum(p for _, p in rows):
        return rows
    if truncated and rest >= 1:
        return rows + [['other', rest]]
    big = max(range(len(rows)), key=lambda k: rows[k][1])
    rows[big][1] += rest
    return rows


def overview(home, only=None, days=7, now=None):
    now = now or time.time()
    keep = ('calls', 'weighted', 'prev_weighted', 'change_pct', 'by_model', 'by_profile', 'by_project')

    def pick(d):  # by_project -> [[name, pct of weighted]], the same shape as by_model / by_profile
        total = d['weighted'] or 1
        return {k: to_100([[n, round(100 * w / total)] for n, w in d[k]] if k == 'by_project' else d[k], d['truncated'][k] or (k == 'by_project' and sum(w for _, w in d[k]) < (d['weighted'] or 0)))  # left-out weight = cut
                if k.startswith('by_') else d[k] for k in keep}

    return dict(label=LABEL, week_days=days, today=pick(summary.build(home, _only(only), 1, now, light=True, scope_sessions=True)),  # light: no tool/waste scan the page never shows
                week=pick(summary.build(home, _only(only), days, now, light=True, scope_sessions=True)))


def _breakdown(home, only, days, now, pad=0):
    """(rows from the last `days` (+pad) days, session meta, config multipliers) for the breakdown routes."""
    now = now or time.time()
    cfg = sources.load_config(home)
    return (sources.load_requests(home, _only(only), now - (days + pad) * 86400), sources.load_sessions(home, _only(only)),
            cfg.get('multipliers'), now)


def models(home, only=None, days=7, now=None):
    rows, meta, mult, now = _breakdown(home, only, days, now)
    # `weights`: how weighted units are formed, so the page can explain the metric without hard-coding it
    return dict(breakdown.models_report(rows, meta, mult), days=days, weights=dict(DEFAULT_WEIGHTS), model_multipliers=bool(mult))


def sessions(home, only=None, days=7, now=None):
    rows, meta, mult, now = _breakdown(home, only, days, now)
    return dict(breakdown.sessions_report(rows, meta, mult, TOP_SESSIONS), days=days)


def trend(home, only=None, days=14, now=None):
    rows, meta, mult, now = _breakdown(home, only, days, now, pad=1)
    return breakdown.trend_report(rows, meta, days, now, mult, covered_from=sources.ledger_start(home, _only(only)))


def anomalies_report(home, only=None, days=28, now=None):
    from . import anomalies
    rows, meta, mult, now = _breakdown(home, only, days, now, pad=anomalies.BASELINE_DAYS + 2)
    out = anomalies.report(rows, meta, now, days, mult, covered_from=sources.ledger_start(home, _only(only)))
    return dict(out, assessment=assessment(out['summary']))


def assessment(s):
    """Whether days and sessions were actually scored, so a page can say "not enough history" instead of "0 unusual".
    Each part: 'assessed' (at least one value had a baseline), 'insufficient_history' (values exist, none could be
    scored) or 'nothing_to_assess' (no sessions in the recent window). A zero count is only meaningful when 'assessed'."""
    scored_sessions = s['sessions_considered'] - s['sessions_unscored']
    return dict(days='assessed' if s['metrics_scored'] else 'insufficient_history',
                sessions='nothing_to_assess' if not s['sessions_considered'] else 'assessed' if scored_sessions else 'insufficient_history')


def tools(home, only=None, days=7, now=None):
    now = now or time.time()
    d = attrib.tools_report(sources.load_tool_results(home, _only(only), now - days * 86400), top=15)
    for t in d['tools'] + d['terminal_families']:
        t['upper_bound'] = t['upper_bound_calls'] > 0
    keys = ('note', 'terminal_note', 'tool_results', 'bounded_results', 'cce_calls', 'cce_calls_terminal',
            'cce_calls_mcp', 'tools', 'terminal_families')
    return dict({k: d[k] for k in keys}, days=days)


def waste(home, only=None, days=7, now=None):
    now = now or time.time()
    since = now - days * 86400
    d = attrib.waste_report(sources.load_requests(home, _only(only), since, columns=attrib.WASTE_COLUMNS),
                            sources.load_tool_results(home, _only(only), since))
    return dict(days=days, heuristic_note=d['heuristic_note'], estimate_note='tokens are chars/4 or ledger counts: estimates',
                findings=[dict(what=f['kind'].replace('_', ' '), kind=f['kind'], count=f['count'], tokens=f['tokens'],
                               worst=f['worst'], heuristic=bool(f.get('heuristic')), fix=f['fix']) for f in d['findings']])


def context(home, only=None, now=None):
    """Latest chat of each profile (fresh first, `default` = the hub chat pinned first; idle chats last; top 3).
    Top-level fields mirror chats[0]; an idle chat reports status 'idle'. The cap, hand-off thresholds and idle limit
    come from summary, so the page never hard-codes them. Not cached by the route: age moves with the clock."""
    chats = [dict(c, measured_at=_iso(c['started_at'])) for c in summary.context_chats(home, _only(only), now)]
    first = chats[0] if chats else dict(status='unknown', context_tokens=None, pct=None, session=None, profile=None)
    lim = summary.limits(home)
    return dict(cap=lim['cap'], handoff_soon=lim['soon'], handoff_now=lim['now'], stale_s=summary.STALE_S, chats=chats,
                attention=attention(chats), **{k: first[k] for k in ('status', 'context_tokens', 'pct', 'session', 'profile')})


ATTENTION = ('handoff now', 'handoff soon')


def attention(chats):
    """The chat a hand-off warning is about: the most urgent non-idle chat at or past a hand-off threshold, or None.
    An idle chat (last call older than summary.STALE_S) is never a warning: its reading is old, not live."""
    hot = [c for c in chats if c['status'] in ATTENTION]
    return min(hot, key=lambda c: (ATTENTION.index(c['status']), -c['context_tokens'])) if hot else None


def _iso(epoch):
    return None if epoch is None else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


def windows(home, only=None, now=None):
    now = now or time.time()
    cfg = sources.load_config(home)
    d = attrib.windows_report(sources.load_requests(home, _only(only), now - 7 * 86400), now,
                              multipliers=cfg.get('multipliers'), meta=sources.load_sessions(home, _only(only)),
                              route_limits=cfg.get('routes'))
    return dict(label=d['label'], interactive_reserve=d['interactive_reserve'], routes=d['routes'],
                note='limit is "unknown" unless set in limits.json; account is not recorded, route = provider')


# Fixed priority, highest first: a rule that fires takes its slot, so a hand-off-level context (>= summary.SOON) is
# always first. Measured findings precede estimates; within a tier the order is by how directly the user can act.
# Evidence sizes are never compared with each other (they mix weighted units, tokens and re-read upper bounds).
PRIORITY = ('context', 'home_folder', 'idle_rebuilds', 'tool_reread', 'repeated_reads', 'large_results')


def context_rec(home, only=None, now=None):
    """The context recommendation, always computed from the live chat (its age moves with the clock), or None."""
    chat = (summary.context_chats(home, _only(only), now) or [None])[0]  # the chat the meter leads with
    if chat and chat['status'] != 'idle' and chat['context_tokens'] >= summary.limits(home)['soon']:  # an idle chat never drives it
        return dict(kind='context', title='Your main chat has a very large context' if chat['main'] else 'A chat has a very large context',
                    evidence={'context_tokens': chat['context_tokens'], 'cap': chat['cap'], 'pct': chat['pct'], 'status': chat['status'],
                              'profile': chat['profile']},
                    action='Write a handoff note and continue in a fresh session.', confidence='measured')


def with_context(out, home, only=None, now=None):
    """A (possibly cached) recommendations payload with a fresh context rec in front; `out` is not modified."""
    rest = [{k: v for k, v in r.items() if k != 'rank'} for r in out['recommendations'] if r['kind'] != 'context']
    c = context_rec(home, only, now)
    return dict(out, recommendations=[dict(rank=i, **r) for i, r in enumerate(([c] if c else []) + rest, 1)][:MAX_RECS])


def recommendations(home, only=None, days=7, now=None, context=True):
    now = now or time.time()
    only, since = _only(only), now - days * 86400
    rows = sources.load_requests(home, only, since)
    results = sources.load_tool_results(home, only, since)
    cfg = sources.load_config(home)
    recs = {}

    def add(slot, kind, title, evidence, action, confidence):
        recs[slot] = dict(kind=kind, title=title, evidence=evidence, action=action, confidence=confidence)

    proj = attrib.projects_report(rows, sources.load_sessions(home, _only(only)), top=50, multipliers=cfg.get('multipliers'))
    # shares among calls with known usage; a project with none (weighted None) adds nothing to either side
    total = sum(p['weighted'] or 0 for p in proj['projects'])
    home_w = next((p['weighted'] or 0 for p in proj['projects'] if p['project'] == attrib.NO_PROJECT), 0)
    if total and home_w / total > 0.5:
        add('home_folder', 'home_folder', 'Most usage comes from chats opened in the home folder',
            {'home_folder_share_pct': round(100 * home_w / total), 'weighted_units': home_w, 'label': LABEL},
            'Open chats inside the project folder so context and tools stay scoped to it.', 'measured')
    by_kind = {f['kind']: f for f in attrib.waste_report(rows, results)['findings']}
    f = by_kind.get('idle_gap_cache_rebuilds')
    if f:
        add('idle_rebuilds', f['kind'], 'Chats left idle had to rebuild their cache',
            {'rebuilds': f['count'], 'cache_write_tokens': f['tokens'], 'worst_gap': f['worst']},
            'Hand off or batch the work so a session is not left idle past the cache lifetime.', 'measured')
    f = by_kind.get('repeated_file_reads')
    if f:
        add('repeated_reads', f['kind'], 'The same files are read more than once in a session',
            {'files': f['count'], 'repeat_read_tokens': f['tokens'], 'worst': f['worst']},
            'Re-use the earlier read or grep for the lines you need.', 'estimate')
    f = next((v for k, v in by_kind.items() if k.startswith('results_over_')), None)
    if f:
        add('large_results', f['kind'], 'Some tool results are very large',
            {'results': f['count'], 'result_tokens': f['tokens'], 'worst_tool': f['worst'], 'threshold': f['kind']},
            'Limit or paginate output (head, grep, offsets) before it enters context.', 'estimate')
    top = (attrib.tools_report(results, top=1)['tools'] or [None])[0]
    all_reread = sum(r['chars'] // 4 * r['later_calls'] for r in results)
    if top and all_reread and top['reread_tokens'] / all_reread > 0.4 and top['reread_tokens'] >= 100_000:
        add('tool_reread', 'tool_reread', 'One tool dominates re-read context',
            {'tool': top['tool'], 'reread_tokens': top['reread_tokens'],
             'share_pct': round(100 * top['reread_tokens'] / all_reread), 'upper_bound': top['upper_bound_calls'] > 0},
            'Ask this tool for narrower results, or move its output out of the chat.', 'estimate')
    ordered = [recs[k] for k in PRIORITY if k in recs]
    out = dict(days=days, label=LABEL, note='rule-based from measured data; no savings are promised',
               recommendations=[dict(rank=i, **r) for i, r in enumerate(ordered[:MAX_RECS], 1)])
    return with_context(out, home, only, now) if context else out


ORDER_NOTE = ('Ordered by strength of evidence, then how directly you can act, then how many sessions are affected. '
              'Sizes are not compared between cards: they measure different things.')
# Plain-English headlines, by rule (or rule:association / rule:status). The engine's own title stays in `title`.
PLAIN = {
    'R01': "A tool's output takes up a lot of context",
    'R02': 'The same file is read more than once in a session',
    'R03': 'Context is growing large in some chats',
    'R04:idle': 'Cache may be rebuilding after idle periods',
    'R04:context_rewrite': 'Cache may be rebuilding after the prompt shrank',
    'R04:unexplained': 'The cache is rebuilding without a clear trigger',
    'R05': 'One model carries most of the usage',
    'R06': 'Delegated subagents use a large share',
    'R07': 'Some model calls keep failing',
    'R08': 'Some days or sessions look unusual',
    'R09': 'A usage budget is nearly used',
    'R10': 'Some groups use more per verified success',
    'R10:collect_evidence': 'Too few recorded outcomes to compare efficiency yet',
    'R12': 'A compression experiment met its target',
    'R13': 'Some calls mostly wait for the first output',
    'R14': 'One project stands out from comparable ones',
    'R15': 'A repeated tool pattern could be simplified',
    'R16': 'Usage per verified success changed over time',
    'R16:collect_evidence': 'Too few verified outcomes to compare efficiency yet',
}
# What the observation sentence says the number is, by rule/association (else by impact metric).
OBSERVED = {
    'R04:idle': '{v} cache-write tokens followed idle gaps',
    'R04:context_rewrite': '{v} cache-write tokens followed a shorter prompt (possibly compaction or pruning)',
    'R04:unexplained': '{v} cache-write tokens were written with no idle gap, model switch or context change',
    'R13': 'In the largest affected group of comparable calls, the median wait before the first output was {v} s',
}
METRIC_WORDS = {
    'cache_write_tokens': '{v} cache-write tokens', 'weighted_units': '{v} weighted units',
    'estimated_context_exposure_tokens': '{v} tokens of tool output re-sent as context', 'failed_calls': '{v} failed model calls',
    'mean_result_est_tokens': '{v} tokens per tool result on average', 'pct_of_configured_limit': '{v}% of a configured budget',
    'joined_tasks': '{v} recorded outcomes', 'joined_outcomes_in_comparable_strata': '{v} comparable recorded outcomes',
}
QUALIFIER = {'upper_bound': 'up to ', 'estimate': 'about ', 'simulated': 'a simulated '}
EVIDENCE = {'observed': 'Observed in your data', 'experimentally_verified': 'Verified by an experiment',
            'inferred': 'Inferred: the cause is not verified', 'simulated': 'Simulated, not measured',
            'insufficient_evidence': 'Not enough evidence yet'}


def _compact(v):
    if isinstance(v, float) and abs(v) < 1000:
        return f'{v:.2f}'.rstrip('0').rstrip('.')
    for at, suf in ((1e9, 'B'), (1e6, 'M'), (1e3, 'K')):
        if abs(v) >= at:
            x = v / at
            return f'{x:.0f}{suf}' if abs(x) >= 10 else f'{x:.1f}{suf}'
    return str(round(v))


def plain(f, days):
    """A finding as {headline, observation, evidence, measured}: short, no cause or savings claimed beyond the engine's
    evidence level. The observation restates the impact the engine measured (with its qualifier: 'up to', 'about') and
    the share of the window it is, so a small share is not read as important."""
    key = f"{f['rule']}:{f['scope'].get('association') or f['status']}"
    head = PLAIN.get(key) or PLAIN.get(f['rule']) or f['title']
    i = f['impact']
    if i.get('value') is None:
        obs = None
    else:
        v = QUALIFIER.get(i['qualifier'], '') + _compact(i['value'])
        text = (OBSERVED.get(key) or OBSERVED.get(f['rule']) or METRIC_WORDS.get(i['metric'])
                or f"{i['metric'].replace('_', ' ')}: {{v}}").format(v=v)
        share = i.get('share_of_window_input', i.get('share_of_window_weighted'))
        of = 'input tokens' if 'share_of_window_input' in i else 'all weighted units'
        obs = (f'{text} in the last {days} day{"s" if days != 1 else ""}'
               + (f' ({max(0.1, round(100 * share, 1)) if share else 0:g}% of {of})' if share is not None else '') + '.')
    level = f['evidence_level']
    return dict(headline=head, observation=obs, evidence=EVIDENCE.get(level, level.replace('_', ' ')),
                measured=level in ('observed', 'experimentally_verified'))


def optimise(home, only=None, days=7, now=None):
    """The `tokenscope optimise` findings for the dashboard: the engine's own text and numbers, pre-formatted here so the
    page computes nothing. Scope values are names (tool, profile, model), never paths or session ids."""
    from . import optimise as op
    # Shared outcome and experiment stores have no trusted profile ownership, even for a combined scope.
    doc = op.build(home, only, days, now, scope_sessions=True, include_shared_evidence=False)
    c = doc['coverage']
    keep = lambda f: dict(  # noqa: E731
        priority=f['priority'], id=f['id'], rule=f['rule'], status=f['status'], evidence_level=f['evidence_level'],
        title=f['title'], scope=', '.join(f"{k} {', '.join(v) if isinstance(v, list) else v}" for k, v in f['scope'].items() if k != 'source'),
        impact=op._impact_line(f), action=f['recommendation']['action'], risk=(f['recommendation']['tradeoffs'] or [None])[0],
        verify=f['verification'].get('method', '').replace('_', ' '), limitations=f['limitations'][:2],
        overlaps_with=f['overlaps_with'], inspect=f['inspect'][0],
        # additive: a plain-English card (headline, observation, evidence wording) and the detail behind it
        plain=plain(f, days), reason=f['recommendation']['reason'], tradeoffs=f['recommendation']['tradeoffs'],
        cause=f['possible_cause'], alternatives=f['alternative_explanations'][:3])
    return dict(days=days, label=LABEL, schema=doc['schema'], conclusion=doc['conclusion'], order=ORDER_NOTE,
                coverage=dict(covered_days=c['covered_days'], requested_days=c['requested_days'],
                              retention_limited=c['retention_limited'], outcomes_joined=c['outcomes']['joined']),
                total=len(doc['findings']), findings=[keep(f) for f in doc['findings'][:MAX_RECS]],
                note='impacts overlap and are not additive; nothing is changed automatically')
