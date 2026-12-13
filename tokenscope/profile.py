"""`tokenscope profile`: a profiler-style report of where an agent's context went. Read-only, local, no model calls.

build() is pure (rows, session meta and tool results in, a plain dict out) so other sources can pass extra tool
results later; render*() print it; run() is the CLI wrapper. Unknown is not zero: a call without reported usage is
counted, never summed. Weighted units are a proxy, not billing. Tool-result sizes are estimates (chars/4)."""

import json
import math
import sys
import time
from collections import defaultdict

from . import anomalies, attrib, breakdown, sources, summary
from .diagnose import DEFAULT_WEIGHTS, LABEL, usage_known

SCHEMA = 'tokenscope.profile.v1'
REBUILD_MIN = breakdown.REBUILD_MIN  # cache-write tokens that count as a rebuild
IDLE_S = 300  # a rebuild after a longer gap than this is an idle (cache-expiry) rebuild, as in attrib.waste_report
ANOMALY_MIN_PEERS = 7  # anomalies' default min_baseline
ANOMALY_THRESHOLD = 3.5  # anomalies' default threshold
OUTCOME_HINT = 'no outcomes recorded: start with `tokenscope outcome run --id ID -- pytest`'
NO_RESULTS = ('no tool results found (they come from Hermes state.db, or Claude Code transcripts with --source); '
              'usage sections above are unaffected')
CLAUDE_AGENT = 'agent:claude-code'
BAR_FULL, BAR_EMPTY = '▓', '░'
_ASCII = str.maketrans({BAR_FULL: '#', BAR_EMPTY: '.', **dict(zip(breakdown.BARS, breakdown.ASCII_BARS))})
SPARK_WIDTH = 60
TIMELINE_ROWS = 40


def _pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def usage_split(rows):
    """Token split over calls with known usage; the rest are counted. A known call whose cache fields are NULL is kept
    out of the cache split (its input goes to the separate 'cache_unreported' part) so unknown cache is never read as
    0; it is counted in cache_unreported_calls. No rows at all -> empty_window (zeros, not unknown)."""
    t = dict(cache_read=0, cache_write=0, uncached=0, cache_unreported=0, output=0)
    unknown = unreported = 0
    for r in rows:
        if not usage_known(r):
            unknown += 1
            continue
        read, write = r['cached_input_tokens'], r['cache_write_tokens']
        t['output'] += r['output_tokens']
        if read is None or write is None:
            unreported += 1
            t['cache_unreported'] += r['input_tokens']
            continue
        t['cache_read'] += read
        t['cache_write'] += write
        t['uncached'] += max(r['input_tokens'] - read - write, 0)
    total, split = sum(t.values()), t['cache_read'] + t['cache_write'] + t['uncached']
    known, empty = len(rows) - unknown, not rows
    return dict(known_calls=known, unknown_usage_calls=unknown, cache_unreported_calls=unreported, empty_window=empty,
                input_tokens=split + t['cache_unreported'] if known else 0 if empty else None,
                output_tokens=t['output'] if known else 0 if empty else None,
                parts={k: dict(tokens=v if known else 0 if empty else None, share_pct=_pct(v, total)) for k, v in t.items()},
                cache_read_share_of_input_pct=_pct(t['cache_read'], split))


def _calls(rows):
    return sorted((r for r in rows if r['kind'] == 'main'), key=lambda r: (r['started_at'] or 0, r['ended_at'] or 0))


def _rebuilds(calls):
    """[(call index, gap seconds or None, idle)] for each call after the first that wrote >= REBUILD_MIN cache tokens
    and did not mostly read them (an incremental append that reads more than it writes is not a rebuild)."""
    out = []
    for i in range(1, len(calls)):
        a, b = calls[i - 1], calls[i]
        write = b['cache_write_tokens'] or 0
        if write >= REBUILD_MIN and (b['cached_input_tokens'] or 0) < write:
            gap = b['started_at'] - a['ended_at'] if a['ended_at'] and b['started_at'] else None
            out.append((i, gap, gap is not None and gap > IDLE_S))
    return out


def _sessions(rows, meta, mult):
    by = defaultdict(list)
    for r in rows:
        if r['session_id']:
            by[r['session_id']].append(r)
    out = []
    for sid, rs in by.items():
        calls = _calls(rs)
        ws = [w for w in (attrib.weighted_or_none(r, DEFAULT_WEIGHTS, mult, meta) for r in rs) if w is not None]
        peaks = [r['input_tokens'] for r in calls if r['input_tokens'] is not None]
        rb = _rebuilds(calls)
        out.append(dict(session=sources.sid8(sid), profile=rs[0]['profile'], calls=len(rs),
                        weighted=round(sum(ws)) if ws else None, unknown_usage_calls=len(rs) - len(ws),
                        peak_prompt_tokens=max(peaks, default=None),
                        cache_rebuilds=len(rb),
                        idle_rebuilds=sum(idle for _, _, idle in rb), _w=sum(ws) if ws else None))
    return out


def _flag(sessions):
    """Reason flags per session. 'anomalous' reuses anomalies.score (modified z on log1p, threshold/min-peers as in
    `tokenscope anomalies`) against the OTHER sessions of this window, for the heaviest 50 only (cheap)."""
    logs = {s['session']: math.log1p(s['_w']) for s in sessions if s['_w'] is not None}
    heavy = sorted(logs, key=logs.get, reverse=True)[:50]
    for s in sessions:
        s['flags'] = []
        if (s['peak_prompt_tokens'] or 0) > summary.SOON:
            s['flags'].append(f'context > {summary.SOON // 1000}K')
        if s['idle_rebuilds']:
            s['flags'].append(f"{s['idle_rebuilds']} idle rebuild{'s' * (s['idle_rebuilds'] > 1)}")
        if s['session'] in heavy:
            peers = [v for k, v in logs.items() if k != s['session']]
            if len(peers) >= ANOMALY_MIN_PEERS:
                z = anomalies.score(logs[s['session']], peers)[1]
                if z is not None and z >= ANOMALY_THRESHOLD:
                    s['flags'].append('anomalous vs other sessions')
    return sessions


def _outcome_block(report, note):
    if report is None:
        return dict(available=False, hint=note or OUTCOME_HINT)
    keys = ('tasks', 'passed', 'failed', 'joined', 'joined_successes', 'unjoined', 'unknown_usage', 'total_weighted',
            'weighted_per_success', 'weighted_per_success_text', 'weighted_per_success_ci95', 'overlapping_tasks',
            'small_sample', 'min_reliable_n', 'pass_rate')
    return dict(available=True, **{k: report[k] for k in keys})


def build(rows, meta, results, outcomes=None, *, days=7, session=None, multipliers=None, top=5, outcome_note=None):
    """Pure. rows: ledger rows (sources.load_requests shape, 'profile' set); meta: sources.load_sessions; results:
    list of tool-result dicts (sources.load_tool_results shape; extend with other sources by concatenating);
    outcomes: an outcomes.report() dict or None. session: raw session id for the per-call timeline. The two modes share
    the schema id but differ in shape (session mode has no 'outcomes'/'consumers'): consumers branch on 'mode'."""
    days = int(days) if float(days).is_integer() else days
    if session is not None:
        return _build_session(rows, meta, results, session, days, multipliers, top)
    mult = multipliers or {}
    sess = _flag(_sessions(rows, meta, mult))
    flagged = sorted((s for s in sess if s['flags']), key=lambda s: -(s['_w'] or 0))
    tools = attrib.tools_report(results, top)
    waste = attrib.waste_report(rows, results)
    by_model = defaultdict(float)
    for r in rows:
        if usage_known(r):
            by_model[r['model'] or (meta.get(r['session_id']) or {}).get('model') or 'unknown'] += attrib.weighted_or_none(
                r, DEFAULT_WEIGHTS, mult, meta)
    ws = [w for w in (attrib.weighted_or_none(r, DEFAULT_WEIGHTS, mult, meta) for r in rows) if w is not None]
    clean = lambda s: {k: v for k, v in s.items() if not k.startswith('_')}
    return dict(schema=SCHEMA, mode='aggregate', label=LABEL, window_days=days, calls=len(rows), sessions=len(sess),
                profiles=sorted({r['profile'] for r in rows}), weighted=round(sum(ws)) if ws else 0 if not rows else None,
                usage=usage_split(rows),
                consumers=dict(available=bool(results), **tools),
                waste=waste, inefficient_sessions=[clean(s) for s in flagged[:top]], flagged_sessions=len(flagged),
                outcomes=_outcome_block(outcomes, outcome_note),
                first_fix=summary.first_action(dict(waste=waste['findings'], by_model=summary._shares(by_model, 3))))


def _group_tokens(results):
    g = defaultdict(lambda: [0, 0])
    for r in results:
        g[attrib.tool_group(r['tool'])][0] += 1
        g[attrib.tool_group(r['tool'])][1] += r['chars'] // 4
    return [dict(tool=k, calls=c, est_tokens=t) for k, (c, t) in sorted(g.items(), key=lambda kv: -kv[1][1])]


def _build_session(rows, meta, results, session, days, multipliers, top):
    mine = [r for r in rows if r['session_id'] == session]
    res = sorted((r for r in results if r['session'] == session), key=lambda r: r['ts'] or 0)
    calls = sorted(mine, key=lambda r: (r['started_at'] or 0, r['ended_at'] or 0))
    main = _calls(mine)
    rebuilt = {id(main[i]): (gap, idle) for i, gap, idle in _rebuilds(main)}
    starts = [c['started_at'] or 0 for c in calls]
    slots = defaultdict(list)  # tool results land on the next call (they sit in its prompt); None = after the last call
    for r in res:
        k = sum(s <= (r['ts'] or 0) for s in starts)
        slots[k if k < len(calls) else None].append(r)
    t0 = starts[0] if starts else 0
    timeline = []
    for i, c in enumerate(calls):
        known = usage_known(c)
        gap, idle = rebuilt.get(id(c), (None, False))
        timeline.append(dict(
            index=i + 1, offset_s=round(starts[i] - t0), kind=c['kind'], usage_known=known,
            prompt_tokens=c['input_tokens'] if known else None, cache_read=c['cached_input_tokens'] if known else None,
            cache_write=c['cache_write_tokens'] if known else None, output_tokens=c['output_tokens'] if known else None,
            rebuild=None if id(c) not in rebuilt else ('idle' if idle else 'busy'), gap_s=None if gap is None else round(gap),
            tools=_group_tokens(slots.get(i, []))))
    ws = [w for w in (attrib.weighted_or_none(r, DEFAULT_WEIGHTS, multipliers, meta) for r in calls) if w is not None]
    peaks = [t['prompt_tokens'] for t in timeline if t['prompt_tokens'] is not None]
    waste = attrib.waste_report(mine, [dict(r) for r in res])
    return dict(schema=SCHEMA, mode='session', label=LABEL, window_days=days, session=sources.sid8(session),
                profile=mine[0]['profile'] if mine else None, usage=usage_split(mine),
                totals=dict(calls=len(calls), weighted=round(sum(ws)) if ws else None,
                            unknown_usage_calls=len(calls) - len(ws), peak_prompt_tokens=max(peaks, default=None),
                            cache_rebuilds=len(rebuilt), idle_rebuilds=sum(i for _, i in rebuilt.values()),
                            tool_results=len(res), tool_result_tokens=sum(r['chars'] // 4 for r in res)),
                prompt_sparkline=_sparkline([t['prompt_tokens'] for t in timeline]),
                timeline=timeline, after_last_call=_group_tokens(slots.get(None, [])), waste=waste,
                first_fix=summary.first_action(dict(waste=waste['findings'], by_model=[])))


def _sparkline(values):
    if len(values) > SPARK_WIDTH:  # bucket maxima; None stays blank only when the whole bucket is unknown
        step = len(values) / SPARK_WIDTH
        chunks = [[v for v in values[int(i * step):int((i + 1) * step)] if v is not None] for i in range(SPARK_WIDTH)]
        values = [max(c) if c else None for c in chunks]
    return breakdown.sparkline(values)


# ---- text ----

def _n(v):
    return 'unknown' if v is None else f'{v:,}'


def fit(text):
    """Make text printable on this stdout: block bars degrade to ASCII, anything else unencodable becomes '?'."""
    enc = getattr(sys.stdout, 'encoding', None) or 'ascii'
    try:
        text.encode(enc)
        return text
    except (UnicodeEncodeError, LookupError):
        if enc == 'ascii' or not _known_codec(enc):
            enc = 'ascii'
        return text.translate(_ASCII).encode(enc, 'replace').decode(enc)


def _known_codec(name):
    try:
        ''.encode(name)
        return True
    except LookupError:
        return False


def _bar(pct, width=20):
    full = round(width * (pct or 0) / 100)
    return BAR_FULL * full + BAR_EMPTY * (width - full)


def _finding_lines(findings):
    names = (('repeated_file_reads', 'REPEATED FILE READS', 'files re-read; extra-read tokens'),
             ('results_over', 'EXPENSIVE TOOL OUTPUTS', 'results over 20K tokens; tokens'),
             ('idle_gap_cache_rebuilds', 'IDLE CACHE REBUILDS', 'rebuilds after idle >5min; cache-write tokens'))
    lines = []
    for key, title, what in names:
        f = next((f for f in findings if f['kind'].startswith(key)), None)
        if f is None:
            lines.append(f'{title}: none found')
            continue
        lines.append(f"{title}: {f['count']:,} ({what} {f['tokens']:,}); worst {f['worst']}")
        lines.append(f"  fix: {f['fix']}")
    heur = next((f for f in findings if f['kind'].startswith('unreferenced')), None)
    if heur:
        lines.append(f"  heuristic: {heur['count']:,} large results ({heur['tokens']:,} tokens) never referenced later; {heur['fix']}")
    return lines


def render(d):
    u = d['usage']
    if u['empty_window']:
        return fit(f"tokenscope profile: no calls in the last {d['window_days']:g}d (try a longer --days)")
    head = [f"tokenscope profile: last {d['window_days']:g}d, {d['calls']:,} calls, {d['sessions']:,} sessions, "
            f"profiles {', '.join(d['profiles']) or 'none'}",
            f"weighted units: {d['label']}; total {_n(d['weighted'])}"
            + (f" ({u['unknown_usage_calls']:,} calls with unknown usage left out)" if u['unknown_usage_calls'] else ''), '']
    where = [f"WHERE THE CONTEXT WENT (tokens: input {_n(u['input_tokens'])} + output {_n(u['output_tokens'])}; "
             f"cache reads = {'unknown' if u['cache_read_share_of_input_pct'] is None else str(u['cache_read_share_of_input_pct']) + '%'} of input)"]
    for key, label in (('cache_read', 'cache reads  (re-read history)'), ('cache_write', 'cache writes (rebuilt/new context)'),
                       ('uncached', 'uncached input'), ('cache_unreported', 'input, cache not reported'), ('output', 'output')):
        p = u['parts'][key]
        if key == 'cache_unreported' and not u['cache_unreported_calls']:
            continue
        where.append(f"  {label:<34} {_bar(p['share_pct'])} {'unknown' if p['share_pct'] is None else format(p['share_pct'], '5.1f') + '%'} "
                     f"{_n(p['tokens']):>14}")
    if u['unknown_usage_calls'] or u['cache_unreported_calls']:
        where.append(f"  unknown usage: {u['unknown_usage_calls']:,} calls counted, not summed"
                     + (f"; {u['cache_unreported_calls']:,} known calls report no cache fields (input shown apart, no cache share)" if u['cache_unreported_calls'] else ''))
    c = d['consumers']
    cons = ['', 'TOP CONTEXT CONSUMERS (est. re-read tokens = result tokens x later turns; chars/4)']
    if not c['available']:
        cons.append('  ' + NO_RESULTS)
    else:
        cons += [f"  {t['tool']:<24} calls {t['calls']:>5,}  result~{t['result_tokens']:>11,}  reread~{t['reread_tokens']:>13,}  "
                 f"largest~{t['max_result_tokens']:,}" for t in c['tools']]
        cons.append(f"  upper bound for {c['tool_results'] - c['bounded_results']:,} of {c['tool_results']:,} results "
                    '(no compression boundary found after them)')
    sess = ['', f"INEFFICIENT SESSIONS ({d['flagged_sessions']:,} flagged; by weighted units, proxy)"]
    sess += [f"  {s['session']} {s['profile']:<10} calls {s['calls']:>4}  peak {_n(s['peak_prompt_tokens']):>8}  "
             f"weighted {_n(s['weighted']):>11}  rebuilds {s['cache_rebuilds']}  {', '.join(s['flags'])}"
             for s in d['inefficient_sessions']] or ['  none flagged']
    o = d['outcomes']
    out = ['', 'EFFICIENCY VS OUTCOMES']
    if not o['available']:
        out.append('  ' + o['hint'])
    else:
        ci = o['weighted_per_success_ci95']
        out.append(f"  weighted units per verified success: {o['weighted_per_success_text']} (n={o['joined']} joined tasks of "
                   f"{o['tasks']}, {o['joined_successes']} passed"
                   + (f", approx. 95% interval {ci[0]:,.0f}-{ci[1]:,.0f}" if ci else '; no interval') + ')')
        if o['unknown_usage'] or o['overlapping_tasks']:
            out.append(f"  {o['unknown_usage']:,} joined tasks with unknown usage; {o['overlapping_tasks']:,} overlapping (hub/child)")
        if o['small_sample']:
            out.append(f"  small sample: fewer than {o['min_reliable_n']} joined tasks; read as indicative")
    lines = head + where + cons + [''] + _finding_lines(d['waste']['findings']) + sess + out + ['', 'FIRST FIX: ' + d['first_fix']]
    return fit('\n'.join(lines))


def _off(s):
    h, rem = divmod(int(s), 3600)
    return f'+{h}:{rem // 60:02d}:{rem % 60:02d}' if h else f'+{rem // 60}:{rem % 60:02d}'


def _tools_text(tools):
    return '; '.join(f"{t['tool']}~{t['est_tokens']:,}" + (f" x{t['calls']}" if t['calls'] > 1 else '') for t in tools[:2]) + (
        f' +{len(tools) - 2}' if len(tools) > 2 else '')


def render_session(d):
    t = d['totals']
    lines = [f"tokenscope profile --session {d['session']} ({d['profile']}): {t['calls']:,} calls, weighted "
             f"{_n(t['weighted'])} ({d['label']})" + (f", {t['unknown_usage_calls']:,} with unknown usage left out" if t['unknown_usage_calls'] else ''),
             f"peak prompt {_n(t['peak_prompt_tokens'])}; cache rebuilds {t['cache_rebuilds']} (idle {t['idle_rebuilds']}); "
             f"tool results {t['tool_results']:,} (~{t['tool_result_tokens']:,} tokens, est. chars/4)",
             f"prompt growth: {d['prompt_sparkline']}", '',
             f"{'#':>4} {'offset':>8} {'prompt':>9} {'cache rd':>9} {'cache wr':>9} {'out':>6}  tool results before this call (est. tokens) / flags"]
    tl = d['timeline']
    keep = {i for i, x in enumerate(tl) if x['rebuild'] or x['tools'] or not x['usage_known']} if len(tl) > TIMELINE_ROWS else set(range(len(tl)))
    if len(keep) > TIMELINE_ROWS:  # still too many: flagged calls and the largest tool bursts, plus both ends
        keep = {i for i in keep if tl[i]['rebuild'] or not tl[i]['usage_known']} | set(sorted(
            keep, key=lambda i: -sum(x['est_tokens'] for x in tl[i]['tools']))[:TIMELINE_ROWS // 2])
    keep |= set(range(min(3, len(tl)))) | set(range(max(len(tl) - 3, 0), len(tl)))
    prev = -1
    for i in sorted(keep):
        if i != prev + 1:
            lines.append(f'     ... {i - prev - 1} calls omitted (use --json for all)')
        x = tl[i]
        flag = '' if not x['rebuild'] else ('  REBUILD after idle ' + _off(x['gap_s'])[1:] if x['rebuild'] == 'idle' else '  rebuild')
        lines.append(f"{x['index']:>4} {_off(x['offset_s']):>8} {_n(x['prompt_tokens']):>9} {_n(x['cache_read']):>9} "
                     f"{_n(x['cache_write']):>9} {_n(x['output_tokens']):>6}  {_tools_text(x['tools'])}{flag}")
        prev = i
    if prev != len(tl) - 1:
        lines.append(f'     ... {len(tl) - 1 - prev} calls omitted')
    if d['after_last_call']:
        lines.append('     after last call: ' + _tools_text(d['after_last_call']))
    lines += ['', 'FINDINGS IN THIS SESSION'] + _finding_lines(d['waste']['findings']) + ['', 'FIRST FIX: ' + d['first_fix']]
    return fit('\n'.join(x.rstrip() for x in lines))


# ---- CLI ----

def collect_results(home, only, since, source='hermes', claude_dir=None):
    """Tool results (sources.load_tool_results shape) from --source: Hermes state.db, Claude Code transcripts
    (read at report time, never stored), or both. Claude Code results count as profile 'agent:claude-code'."""
    out = list(sources.load_tool_results(home, only, since)) if source in ('hermes', 'all') else []
    if source in ('claude-code', 'all') and (not only or CLAUDE_AGENT in only):
        from . import claudecode

        out += claudecode.load_tool_results(claudecode.default_dir(claude_dir), since)
    return out


def resolve_session(rows, arg):
    """Raw session id whose id, or 8-char hash (prefix), is `arg`; (id, None) or (None, reason)."""
    ids = {r['session_id'] for r in rows if r['session_id']}
    a = arg.lower()
    hits = sorted(s for s in ids if s == arg or sources.sid8(s).startswith(a))
    if len(hits) == 1:
        return hits[0], None
    return None, (f'session {arg!r} not found in this window (try a longer --days)' if not hits
                  else f'session {arg!r} is ambiguous ({len(hits)} matches); give more characters')


# the only ledger columns profile (and the outcome join it feeds) read: loading just these keeps ~10 of 21 fields per call
COLUMNS = ('event_id', 'kind', 'session_id', 'model', 'started_at', 'ended_at', 'input_tokens', 'output_tokens',
           'cached_input_tokens', 'cache_write_tokens')


def _load_outcomes(home, args, rows, meta, mult):
    from . import outcomes

    try:
        tasks = outcomes.load_tasks(args.results) if args.results else outcomes.load_store(home, args.days)[0]
    except outcomes.NoOutcomes:
        return None, None
    except outcomes.InputError as e:
        return None, f'outcomes unavailable: {e}'
    return outcomes.report(outcomes.join(tasks, rows, meta, mult)), None


def run(args):
    home = sources.hermes_home(args.home)
    source, claude_dir = getattr(args, 'source', 'hermes'), getattr(args, 'claude_dir', None)
    if source == 'claude-code' and args.profile and CLAUDE_AGENT not in args.profile:
        print(f'tokenscope profile: --source claude-code reports {CLAUDE_AGENT} only; drop --profile or use --source all.',
              file=sys.stderr)
        return 2
    only = [CLAUDE_AGENT] if source == 'claude-code' else args.profile  # usage and tool results describe one source
    if not any((d / 'tokenscope' / 'ledger.sqlite3').is_file() for _, d in sources.profile_dirs(home, only)):
        hint = ('Run `tokenscope ingest claude-code` first' if source == 'claude-code' else
                'Install and enable the plugin, restart Hermes, make one call')
        print(f'tokenscope profile: no ledger under {home} yet. {hint}; or pass --home <hermes home>.', file=sys.stderr)
        return 3
    since = time.time() - args.days * 86400
    cfg = sources.load_config(home)
    mult = {**(cfg.get('multipliers') or {}), **(args.multipliers or {})}
    rows, meta = sources.load_requests(home, only, since, columns=COLUMNS), sources.load_sessions(home)
    results = collect_results(home, only, since, source, claude_dir)
    session = None
    if args.session:
        session, why = resolve_session(rows, args.session)
        if why:
            print(f'tokenscope profile: {why}', file=sys.stderr)
            return 2
        # the session may straddle the window edge: its own rows and results are loaded without the cutoff
        rows, results = sources.load_requests(home, only, None, columns=COLUMNS), collect_results(home, only, None, source, claude_dir)
        d = build(rows, meta, results, days=args.days, session=session, multipliers=mult, top=args.top)
    else:
        report, note = _load_outcomes(home, args, rows, meta, mult)
        d = build(rows, meta, results, report, days=args.days, multipliers=mult, top=args.top, outcome_note=note)
    print(json.dumps(d, indent=2) if args.json else (render_session(d) if session else render(d)))
    return 0
