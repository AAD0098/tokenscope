"""`tokenscope cache-sim`: how much recorded traffic is redundant, what a semantic cache would have saved, and what its wrong
hits would have cost. A SIMULATION in weighted proxy units, not money; no cache is built or consulted and nothing here calls
a model. Message text (state.db) is compared in-process only and never leaves it: output holds counts, units and percentages.

A turn is one user message plus everything until the next user message of the same session; its cost is the weighted units
of the ledger rows of that session started inside the turn. A simulated cache runs per threshold over the eligible turns in
time order: a turn hits when a live entry with the same profile and model has identical normalized text (exact) or a word
3-shingle Jaccard >= the threshold (near). Only misses are inserted and an entry lives `--ttl-hours` from its insertion. A hit
whose recorded final answer differs materially from the stored entry's answer (word-set Jaccard) is a likely wrong hit: it
saves nothing and costs a re-ask. Claude Code transcripts are not read (v1)."""

import json
import math
import re
import sqlite3
import sys
import time
import unicodedata
from bisect import bisect_left
from collections import defaultdict, deque

from . import sources
from .counterfactual import InputError, _p, price_factor, units
from .diagnose import usage_known

SCHEMA = 'tokenscope.cachesim.v1'
LABEL = ('SIMULATION: no cache was built or consulted; weighted proxy units, not money; '
         'wrong hits are estimated by a text-divergence proxy')
MAX_CHARS = 20_000
MAX_THRESHOLDS = 20
MAX_POSTING = 200  # a shingle held by more live entries than this cannot discriminate: its lookup is skipped (and counted)
AGREE_SWEEP = (0.3, 0.5, 0.7)
# Words that make an answer depend on when it is asked or on changing state. Matched on whole words, after normalising.
MUTABLE_WORDS = ('today', 'tonight', 'now', 'currently', 'current', 'latest', 'newest', 'recent', 'recently', 'yesterday',
                 'tomorrow', 'this week', 'this month', 'this year', 'this morning', 'status')
MUTABLE = re.compile(r'\b(?:' + '|'.join(w.replace(' ', r'\s+') for w in MUTABLE_WORDS) + r')\b')
REASONS = ('followup', 'tool_dependent', 'mutable', 'empty_text', 'unknown_cost')
CAVEATS = (
    'answer divergence is a proxy: near-identical text can still need a different answer, and different wording can be equivalent',
    'independent generations of a correct answer often differ in wording, so the proxy over-counts wrong hits and the net saving is biased pessimistic',
    'follow-ups are excluded by default and are where most agent traffic is: the cacheable share is a lower bound of redundancy, not of savings',
    'the TTL, keying by profile and model, and the mutable-word list are assumptions; a hit with no answer text on either side is always divergent',
    'only misses are inserted into the simulated cache, so one entry serves hits for its whole TTL; turns with unknown cost fill the cache but are never counted as savings',
    'cost is the weighted units of ledger rows joined to the turn by session and time; a turn with none, or only unknown usage, has unknown cost and is never priced 0',
    'lookups on very common shingles are skipped when finding candidates (turns affected are counted); candidates are scored by their true Jaccard, so this can only miss a near hit whose rarer shingles all differ, never invent one',
)


def normalize(text):
    text = text if isinstance(text, str) else ''
    return ' '.join(unicodedata.normalize('NFKC', text[:MAX_CHARS * 2]).casefold().split())[:MAX_CHARS]


def shingles(norm):
    w = norm.split()
    return frozenset(zip(w, w[1:], w[2:])) if len(w) >= 3 else frozenset(w)


def words(text):
    return frozenset(normalize(text).split())


def jaccard(a, b):
    if not a or not b:
        return 0.0
    c = len(a & b)
    return c / (len(a) + len(b) - c)


def parse_thresholds(text):
    try:
        vals = [float(x) for x in str(text).split(',')]
    except ValueError:
        vals = []
    if not vals or len(vals) > MAX_THRESHOLDS or not all(0 < v <= 1 for v in vals):  # also rejects nan and inf
        raise InputError(f'--thresholds must be a comma list of 1-{MAX_THRESHOLDS} numbers in (0, 1], e.g. 1.0,0.9,0.8')
    return sorted(set(vals), reverse=True)


def _number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        raise InputError(f'not a number: {str(text)[:40]!r}') from None


def load_turns(home, only, since):
    """Turns from state.db messages (read-only): dict(profile, session, ts, end, text, answer, tools, first). Text stays in
    memory only; `answer` is a word set. `first` looks at EVERY user row of the session (inactive and compressed-summary rows
    too) and is never true for a session with a parent. Only turns starting at or after `since` are read. A sqlite error
    propagates (the caller exits 3): a profile is never silently skipped."""
    turns = []
    for profile, db in sources._each_state(home, only):
        cols = {r[1] for r in db.execute('PRAGMA table_info(messages)')}
        flag = '_compressed_summary' if '_compressed_summary' in cols else '0'
        act = 'active = 1' if 'active' in cols else '1 = 1'
        scols = {r[1] for r in db.execute('PRAGMA table_info(sessions)')}
        child = ({r[0] for r in db.execute('SELECT id FROM sessions WHERE parent_session_id IS NOT NULL')}
                 if 'parent_session_id' in scols else set())
        earliest = {}  # session -> id of its first user row by (timestamp, id): active or not, summary or not
        for s, mid in db.execute("SELECT session_id, id FROM messages WHERE role = 'user' AND timestamp IS NOT NULL "
                                 'ORDER BY session_id, timestamp, id'):
            earliest.setdefault(s, mid)
        cur = db.execute(f"SELECT session_id, role, content, tool_calls, timestamp, id FROM messages WHERE {act} AND {flag} IS NOT 1 "
                         "AND role IN ('user','assistant') AND timestamp IS NOT NULL AND timestamp >= ? "
                         'ORDER BY session_id, timestamp, id', (since,))
        got, sid, cur_turn = [], None, None

        def close():
            if cur_turn:
                cur_turn['answer'] = words(cur_turn.pop('last'))
                got.append(cur_turn)

        for s, role, content, tc, ts, mid in cur:
            if s != sid:
                close()
                sid, cur_turn = s, None
            if role == 'user':
                if cur_turn:
                    cur_turn['end'] = ts
                close()
                first = mid == earliest.get(s) and s not in child
                cur_turn = dict(profile=profile, session=s, ts=ts, end=None, text=normalize(content), last='', tools=False,
                                first=first)
            elif cur_turn:
                if tc not in (None, '', '[]', 'null'):
                    cur_turn['tools'] = True
                elif isinstance(content, str) and content.strip():
                    cur_turn['last'] = content[:MAX_CHARS]
        close()
        turns += got
    return turns


def _turn_cost(t, by_session, meta, mult, stats):
    ts, starts = by_session.get(t['session'], ([], []))
    hi = bisect_left(starts, t['end']) if t['end'] is not None else len(ts)
    total, known, model = 0.0, 0, None
    for r in ts[bisect_left(starts, t['ts']):hi]:
        if model is None and r['kind'] == 'main':
            model = r.get('model')
        if not usage_known(r):
            stats['unknown_usage_rows'] += 1
            continue
        f = price_factor(r.get('model'), mult)
        if f is None:
            f, stats['assumed_multiplier_rows'] = 1.0, stats['assumed_multiplier_rows'] + 1
        total += units(r, f)
        known += 1
    model = model or (meta.get(t['session']) or {}).get('model') or ''
    return (total if known else None), model


def _cache_pass(items, th, ttl):
    """One simulated cache at similarity threshold `th`: time order, only misses are inserted, an entry lives `ttl` seconds from
    its insertion, a hit is judged against the stored entry. Returns [(item index, entry index, exact)] and a stats dict.
    The posting lists only GENERATE candidates; a candidate's similarity is the true Jaccard, so a skipped (over-cap)
    shingle never understates it."""
    groups, hits = {}, []
    stats = dict(skipped_lookups=0, skipped_turns=0, posting_entries_visited=0)
    for i, t in enumerate(items):
        g = groups.setdefault(t['key'], dict(exact={}, post={}))
        j = g['exact'].get(t['text'])
        if j is not None and t['ts'] - items[j]['ts'] <= ttl:
            hits.append((i, j, True))
            continue
        if th < 1.0:
            counts, lo, skipped = defaultdict(int), t['ts'] - ttl, 0
            for sh in t['sh']:
                q = g['post'].get(sh)
                if not q:
                    continue
                while q and items[q[0]]['ts'] < lo:
                    q.popleft()
                if len(q) > MAX_POSTING:
                    skipped += 1
                    continue
                stats['posting_entries_visited'] += len(q)
                for c in q:
                    counts[c] += 1
            stats['skipped_lookups'] += skipped
            stats['skipped_turns'] += bool(skipped)
            best, na = None, len(t['sh'])
            for c, n in counts.items():
                nb = len(items[c]['sh'])
                ub = min(n + skipped, na, nb)  # the overlap cannot exceed the counted one plus the skipped shingles
                if ub / (na + nb - ub) < th:
                    continue
                sim = jaccard(t['sh'], items[c]['sh'])
                if sim >= th and (best is None or (sim, c) > best):
                    best = (sim, c)
            if best:
                hits.append((i, best[1], False))
                continue
        g['exact'][t['text']] = i
        for sh in t['sh']:
            g['post'].setdefault(sh, deque()).append(i)
    return hits, stats


def simulate(turns, rows, meta, mult, thresholds, ttl_hours=168.0, answer_agree=0.5, followups=False, tool_turns=False):
    stats = dict(unknown_usage_rows=0, assumed_multiplier_rows=0)
    by_session = defaultdict(list)
    for r in rows:
        if r.get('session_id'):
            by_session[r['session_id']].append(r)
    by_session = {k: (v, [r['started_at'] for r in v])
                  for k, v in ((k, sorted(v, key=lambda r: r['started_at'])) for k, v in by_session.items())}
    turns = sorted(turns, key=lambda t: t['ts'])
    ttl = ttl_hours * 3600
    excluded = {k: 0 for k in REASONS}
    repeats = {k: dict(turns=0, units=0.0, unknown_cost_turns=0) for k in REASONS}
    last_seen, items, all_units = {}, [], 0.0
    for t in turns:
        t['units'], model = _turn_cost(t, by_session, meta, mult, stats)
        all_units += t['units'] or 0.0
        reason = ('followup' if not t['first'] and not followups else 'tool_dependent' if t['tools'] and not tool_turns else
                  'mutable' if MUTABLE.search(t['text']) else 'empty_text' if not t['text'] else
                  'unknown_cost' if t['units'] is None else None)
        key = (t['profile'], model)
        prev = last_seen.get((key, t['text']))
        last_seen[(key, t['text'])] = t['ts']
        if reason:
            excluded[reason] += 1
            if t['text'] and prev is not None and t['ts'] - prev <= ttl:  # redundant, but not safely cacheable
                if t['units'] is None:
                    repeats[reason]['unknown_cost_turns'] += 1
                else:
                    repeats[reason]['turns'] += 1
                    repeats[reason]['units'] += t['units']
        if reason and reason != 'unknown_cost':
            continue
        t['key'], t['sh'] = key, shingles(t['text'])
        items.append(t)  # unknown-cost turns fill the cache but are never counted as savings
    priced = [t for t in items if t['units'] is not None]
    eligible_units = sum(t['units'] for t in priced)
    pct = lambda x, d: None if not d else round(x / d * 100, 2)
    cuts = sorted({*AGREE_SWEEP, answer_agree})
    blocks, work = [], {}
    for th in thresholds:
        hits, work[str(th)] = _cache_pass(items, th, ttl)
        exact = near = unknown = 0
        saved = 0.0
        judged = []  # (units, answer similarity, or None when an answer is empty)
        for i, j, is_exact in hits:
            u = items[i]['units']
            if u is None:
                unknown += 1
                continue
            exact, near, saved = exact + is_exact, near + (not is_exact), saved + u
            a, b = items[i]['answer'], items[j]['answer']
            judged.append((u, jaccard(a, b) if a and b else None))
        sweep = {}
        for c in cuts:
            bad = [u for u, sim in judged if sim is None or sim < c]  # an empty answer is divergent at any cut-off
            net = saved - 2 * sum(bad)  # agreeing units minus divergent units
            sweep[c] = dict(answer_agree=c, divergent_hits=len(bad), net_saving_units=round(net, 2),
                            net_pct_of_eligible_units=pct(net, eligible_units), net_pct_of_all_units=pct(net, all_units))
        head = sweep[answer_agree]
        blocks.append(dict(threshold=th, eligible_turns=len(priced), hits=exact + near, exact_hits=exact, near_hits=near,
                           unknown_cost_hits_not_counted=unknown, divergent_hits=head['divergent_hits'],
                           optimistic_saving_units=round(saved, 2), net_saving_units=head['net_saving_units'],
                           optimistic_pct_of_eligible_units=pct(saved, eligible_units),
                           net_pct_of_eligible_units=head['net_pct_of_eligible_units'],
                           optimistic_pct_of_all_units=pct(saved, all_units), net_pct_of_all_units=head['net_pct_of_all_units'],
                           by_answer_agree=list(sweep.values())))
    return dict(schema=SCHEMA, label=LABEL,
                assumptions=dict(ttl_hours=ttl_hours, answer_agree=answer_agree, thresholds=thresholds, include_followups=followups,
                                 include_tool_turns=tool_turns, key='profile + recorded model of the first main call',
                                 answer_similarity='word-set Jaccard', max_posting_length=MAX_POSTING,
                                 skipped_shingle_lookups={k: v['skipped_lookups'] for k, v in work.items()},
                                 turns_with_skipped_lookups={k: v['skipped_turns'] for k, v in work.items()},
                                 posting_entries_visited={k: v['posting_entries_visited'] for k, v in work.items()},
                                 mutable_words=list(MUTABLE_WORDS)),
                turns=len(turns), turns_eligible=len(priced), turns_unknown_cost=excluded['unknown_cost'],
                all_turn_units=round(all_units, 2), eligible_units=round(eligible_units, 2),
                ledger_rows_unknown_usage_left_out=stats['unknown_usage_rows'],
                ledger_rows_assumed_multiplier=stats['assumed_multiplier_rows'],
                exclusions=excluded,
                redundant_but_excluded={k: dict(turns=v['turns'], units=round(v['units'], 2), unknown_cost_turns=v['unknown_cost_turns'])
                                        for k, v in repeats.items()},
                thresholds=blocks, caveats=list(CAVEATS))


def render(d):
    a = d['assumptions']
    on = lambda x: 'on' if x else 'off'
    lines = [f"tokenscope cache-sim ({d['label']})",
             f"turns {d['turns']:,}; eligible {d['turns_eligible']:,} ({d['eligible_units']:,.0f} of {d['all_turn_units']:,.0f} units); "
             f"unknown cost {d['turns_unknown_cost']:,} (counted, never priced 0); ledger rows with unknown usage left out {d['ledger_rows_unknown_usage_left_out']:,}",
             f"assumptions: ttl {a['ttl_hours']:g} h; keyed by profile and model; answers agree at word-set Jaccard >= {a['answer_agree']:g}; "
             f"follow-ups {on(a['include_followups'])}, tool turns {on(a['include_tool_turns'])}",
             'excluded by default (turns; exact repeats among them = redundant but not safely cacheable):']
    for k, n in d['exclusions'].items():
        rep = d['redundant_but_excluded'][k]
        lines.append(f"  {k:<15} {n:>7,}  repeats {rep['turns']:>6,}  ({rep['units']:,.0f} units, {rep['unknown_cost_turns']:,} of unknown cost)")
    lines.append('threshold  hits (exact+near)  divergent  optimistic saving (% elig / % all)   net of wrong hits (% elig / % all)')
    for b in d['thresholds']:
        cell = lambda u, e, al: f"{u:>9,.0f} ({_p(None if e is None else e / 100)} / {_p(None if al is None else al / 100)})"
        lines.append(f"  {b['threshold']:<8g} {b['hits']:>6,} ({b['exact_hits']:,}+{b['near_hits']:,}) {b['divergent_hits']:>9,}  "
                     f"{cell(b['optimistic_saving_units'], b['optimistic_pct_of_eligible_units'], b['optimistic_pct_of_all_units'])}   "
                     f"{cell(b['net_saving_units'], b['net_pct_of_eligible_units'], b['net_pct_of_all_units'])}")
        lines.append('             net if answers must agree at: ' + ', '.join(
            f"{x['answer_agree']:g} -> {x['net_saving_units']:,.0f} ({x['divergent_hits']:,} divergent)" for x in b['by_answer_agree']))
    lines.append('turns with a skipped over-common shingle lookup (candidates only; similarity stays exact): ' + ', '.join(
        f'{k} -> {v:,}' for k, v in a['turns_with_skipped_lookups'].items()))
    lines += ['caveats:'] + [f'  - {c}' for c in d['caveats']]
    return '\n'.join(lines)


def run(args):
    home = sources.hermes_home(args.home)
    try:
        thresholds = parse_thresholds(args.thresholds)
        ttl_hours, agree = _number(args.ttl_hours), _number(args.answer_agree)
        if not (math.isfinite(ttl_hours) and ttl_hours > 0):
            raise InputError('--ttl-hours must be a number > 0')
        if not 0 <= agree <= 1:  # also rejects nan
            raise InputError('--answer-agree must be a number in [0, 1]')
        if not any((d / 'tokenscope' / 'ledger.sqlite3').is_file() for _, d in sources.profile_dirs(home, args.profile)):
            raise InputError(f'no ledger under {home}; pass --home <hermes home>')
        mult = sources.load_config(home).get('multipliers')
        mult = mult if isinstance(mult, dict) else {}
        since = time.time() - args.days * 86400
        turns = load_turns(home, args.profile, since)
        rows = sources.load_requests(home, args.profile, since)
        meta = sources.load_sessions(home)
    except InputError as e:
        print(f'tokenscope cache-sim: {e}', file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, ValueError) as e:
        print(f'tokenscope cache-sim: could not read the ledger or state ({type(e).__name__})', file=sys.stderr)
        return 3
    d = simulate(turns, rows, meta, mult, thresholds, ttl_hours, agree, args.include_followups, args.include_tool_turns)
    print(json.dumps(d, indent=2) if args.json else render(d))
    return 0
