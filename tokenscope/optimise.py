"""`tokenscope optimise`: evidence-based recommendations over the existing read-only analyses (docs/recommendations.md).

One bounded snapshot is read once (ledger rows, session metadata, tool results, failed calls, outcomes, compression
experiments); each rule is a pure function of that snapshot and returns structured findings. Nothing here parses
rendered output, writes a file, calls a network or a model, or runs a command: suggested commands are fixed strings.

Rules never sum findings into a savings total: impacts are reported per finding with `additive: false`, findings that
share sessions are cross-referenced in `overlaps_with`, and estimates (chars/4, upper bounds) are labelled as such.
A model change is never recommended from usage share alone; without verified outcomes the rule asks for evidence.
"""

import hashlib
import json
import math
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import anomalies, attrib, breakdown, modelcaps, outcomes, profile, sources, summary
from .diagnose import DEFAULT_WEIGHTS, LABEL, usage_known

SCHEMA = 'tokenscope.recommendations.v1'
# Evidence levels, strongest first. 'experimentally_verified' needs a completed paired experiment with a predeclared
# margin (compress-experiment); historical outcomes on unrelated work never reach it.
LEVELS = ('experimentally_verified', 'observed', 'inferred', 'simulated', 'insufficient_evidence')
# Priority tiers, first shown first. Shares decide investigate vs observation; nothing else is scored.
TIERS = ('verified', 'investigate', 'experiment', 'observation', 'collect_evidence')
SIGNIFICANT_SHARE = 0.01  # a finding touching >= 1% of the window's input tokens (or weighted units) is 'investigate'
BIG_RESULT = 20_000       # est. tokens: same threshold as attrib.waste_report and the 'unreferenced' heuristic
R01_MIN_BIG = 3           # a tool needs >= 3 such results (recurrence), or ...
R01_INPUT_SHARE = 0.025   # ... re-read exposure >= 2.5% of the window's input tokens, and ...
R01_MEAN_MIN = 1_000      # ... a mean result >= 1K est. tokens (many small results re-sent = long sessions, R03)
R01_MAX_VOLUME = 2        # at most this many tools flagged on volume alone
R01_VOLUME_MIN_N = 10     # volume needs recurrence: one huge result is not a pattern
R02_MIN_REPEATS = 10      # same-size re-reads of one file in one session, not across a compaction
R03_MIN_CALLS = 10        # main calls with known input in one session before R03 judges it
R03_PRESSURE = 0.5        # input / model capacity at or above this = context pressure (needs a known capacity)
R03_UNCACHED = 0.5        # share of input not read from cache: the context is being re-sent/rewritten, not reused
R03_REBUILD_RATE = 0.25   # share of call-to-call transitions that break the cached prefix (same model, no idle gap)
R03_GROWTH_RATIO, R03_MIN_GROWTH = 2.0, 2_000  # last input >= 2x first and >= 2K more tokens per call
IDLE = 300                # gap (s) after which a cache break is expiry (R04), not a rewrite
DROP = 0.6                # input below 60% of the previous call = context dropped (compaction or hand-off)
R04_TREATMENT = dict(idle='related work batched into fewer, denser sessions', context_rewrite='less frequent, larger compaction',
                     unexplained='stable prompt prefix (fixed toolset, injected context appended, not inserted)')
APPEND = 0.9              # cache read >= 90% of the previous call's input = prefix intact (a large append, not a rebuild)
R04_MIN_REBUILDS = 10
R06_MIN_SHARE, R06_MIN_CHILDREN = 0.25, 5
R07_MIN_FAILED, R07_MIN_SHARE = 10, 0.02
MIN_TASKS = 30            # outcomes' min_reliable_n: below it quality-adjusted claims are not made
R10_MIN_GROUP = 10
MAX_EXPERIMENTS = 5       # compression experiments read per run (bounded)
DEFAULT_TOP = 5
_CTRL = re.compile(r'[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2069\ufeff]')


SAFE_NAME = re.compile(r'[A-Za-z0-9._-]{1,64}')  # experiment names allowed inside a suggested command
MAX_DAYS = 366


def _bound_days(days):
    """A positive, finite window of at most MAX_DAYS: larger values would only scan more and can push timestamps
    before the epoch (OSError on Windows)."""
    d = float(days)
    if not math.isfinite(d) or d <= 0:
        raise ValueError('days must be a positive number')
    return min(d, MAX_DAYS) if not isinstance(days, int) else min(days, MAX_DAYS)


def clean(v, limit=80):
    """Untrusted text (tool, profile, model, file and error names) for any output: control, bidi and line-separator
    characters become '?', length is capped. JSON and HTML escaping happen at their own renderers."""
    s = _CTRL.sub('?', str(v))
    return s if len(s) <= limit else s[:limit - 1] + '\u2026'


def _iso(t):
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _share(part, whole):
    return round(part / whole, 4) if whole and part is not None else None


def _source_of(profile_name):
    if not profile_name.startswith('agent:'):
        return 'hermes'
    return 'claude-code' if profile_name == profile.CLAUDE_AGENT else 'sdk'


# ---- snapshot ------------------------------------------------------------------------------------------------------

class Snapshot:
    """Everything the rules read, loaded once for one bounded window. Rows are the ledger's successful calls."""

    def __init__(self, home, only=None, days=7, now=None, source='hermes', claude_dir=None, multipliers=None):
        self.home, self.days, self.source = Path(home), _bound_days(days), source
        days = self.days
        self.now = now or time.time()
        self.since = self.now - days * 86400
        self.only = [profile.CLAUDE_AGENT] if source == 'claude-code' else (list(only) if only else None)
        cfg = sources.load_config(self.home)
        self.mult = {**(cfg.get('multipliers') or {}), **(multipliers or {})}
        self.route_limits = cfg.get('routes') or {}
        base_since = self.since - (anomalies.BASELINE_DAYS + 2) * 86400
        self.all_rows = sources.load_requests(self.home, self.only, base_since)  # anomalies need the baseline days
        self.rows = [r for r in self.all_rows if r['started_at'] >= self.since]
        self.meta = sources.load_sessions(self.home)
        self.results = list(sources.load_tool_results(self.home, self.only, self.since)) if source in ('hermes', 'all') else []
        self.hermes_results = len(self.results)
        if source in ('claude-code', 'all') and (not self.only or profile.CLAUDE_AGENT in self.only):
            from . import claudecode
            self.results += claudecode.load_tool_results(claudecode.default_dir(claude_dir), self.since)
        self.failed = [r for r in sources.load_latency_rows(self.home, self.only, self.since) if r['outcome'] != 'success']
        self.start = sources.ledger_start(self.home, self.only)
        self.limits = summary.limits(self.home)
        self.caps = modelcaps.load(self.home)
        self.outcome_note = None
        try:
            self.tasks = outcomes.load_store(self.home, days)[0]
        except outcomes.NoOutcomes:
            self.tasks = []
        except (outcomes.InputError, OSError, ValueError) as e:  # unreadable store: degrade, never crash or echo paths
            self.tasks, self.outcome_note = [], f'outcome store unreadable ({type(e).__name__})'
        self.experiments = _experiments(self.home)
        self._derive()

    @classmethod
    def of(cls, *, rows=(), meta=None, results=(), failed=(), tasks=(), experiments=(), days=7, now=None, start=None,
           source='hermes', mult=None, route_limits=None, limits=None, base_rows=(), caps=None):
        """A snapshot from in-memory data (tests, future adapters): same derived fields as a ledger read."""
        s = cls.__new__(cls)
        s.home, s.days, s.source, s.only = Path('.'), _bound_days(days), source, None
        days = s.days
        s.now = now or time.time()
        s.since = s.now - days * 86400
        s.rows = [r for r in rows if r['started_at'] >= s.since]
        s.all_rows = list(base_rows) + list(rows)
        s.meta, s.results, s.failed = meta or {}, list(results), list(failed)
        s.hermes_results = len(s.results)
        s.start = start if start is not None else min((r['started_at'] for r in s.all_rows), default=None)
        s.limits = limits or dict(cap=summary.CAP, soon=summary.SOON, now=summary.NOW)
        s.mult, s.route_limits = mult or {}, route_limits or {}
        s.caps = caps or dict(explicit={}, recorded={})
        s.tasks, s.outcome_note, s.experiments = list(tasks), None, list(experiments)
        s._derive()
        return s

    def _derive(self):
        self.joined = [t for t in outcomes.join(self.tasks, self.rows, self.meta, self.mult) if t['cost'] is not None] if self.tasks else []
        self.w = {id(r): attrib.weighted_or_none(r, DEFAULT_WEIGHTS, self.mult, self.meta) for r in self.rows}
        known = [r for r in self.rows if usage_known(r)]
        self.input_total = sum(r['input_tokens'] for r in known)
        self.weighted_total = sum(v for v in self.w.values() if v is not None)
        self.by_session = defaultdict(list)
        for r in self.rows:
            if r['session_id']:
                self.by_session[r['session_id']].append(r)


def _experiments(home):
    """[(name, compressexp.report)] for at most MAX_EXPERIMENTS experiments; unreadable ones are skipped."""
    from . import compressexp
    d = compressexp.exp_dir(home)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob('*.json'), key=lambda p: (-p.stat().st_mtime, p.name))[:MAX_EXPERIMENTS]:  # newest first
        try:
            out.append((p.stem, compressexp.report(home, p.stem, resamples=200)))
        except Exception:  # noqa: BLE001 - a broken manifest must not break the report; it is listed as unreadable
            out.append((p.stem, None))
    return out


# ---- coverage and capabilities -------------------------------------------------------------------------------------

def coverage(s):
    start = s.start
    covered_from = max(s.since, start) if start is not None else None
    covered = round((s.now - covered_from) / 86400, 2) if covered_from is not None else 0.0
    ts = sorted(r['started_at'] for r in s.rows)
    gaps = [b - a for a, b in zip(ts, ts[1:]) if b - a > 12 * 3600]
    known = sum(usage_known(r) for r in s.rows)
    return dict(
        requested_days=s.days, window_start=_iso(s.since), window_end=_iso(s.now), ledger_start=_iso(start),
        covered_days=covered, retention_limited=bool(start is not None and start > s.since + 3600),
        retention_note='the observer prunes rows older than its retention (default 7 days, TOKENSCOPE_RETENTION_SECONDS); '
                       'days before the earliest row are not observed, never zero',
        calls=len(s.rows), main_calls=sum(r['kind'] == 'main' for r in s.rows), unknown_usage_calls=len(s.rows) - known,
        cache_unreported_calls=sum(usage_known(r) and (r['cached_input_tokens'] is None or r['cache_write_tokens'] is None)
                                   for r in s.rows),
        failed_calls_recorded=len(s.failed), tool_results=len(s.results), tool_results_source=s.source,
        gaps_over_12h=len(gaps), longest_gap_hours=round(max(gaps) / 3600, 1) if gaps else None,
        gap_note='a gap means no call was recorded: idle use and an inactive observer look the same',
        outcomes=dict(tasks=len(s.tasks), joined=len(s.joined), note=s.outcome_note),
        compression_experiments=len(s.experiments),
        not_assessed=['semantic cache (R11): run `tokenscope cache-sim`; offline simulation, kept out of the fast report',
                      'request latency: run `tokenscope latency`; not used for recommendations yet'])


def capabilities(s):
    """Per source present in the window: what this run could actually read. Data-driven: 'unavailable' means none
    was found here, not that the source can never provide it."""
    out = {}
    for kind in sorted({_source_of(r['profile']) for r in s.rows}):
        rs = [r for r in s.rows if _source_of(r['profile']) == kind]
        known = [r for r in rs if usage_known(r)]
        cache = [r for r in known if r['cached_input_tokens'] is not None and r['cache_write_tokens'] is not None]
        level = lambda n, d: 'unavailable' if not n else 'available' if n == d else 'partial'  # noqa: E731
        if kind == 'hermes':
            tools = 'available' if s.hermes_results else 'unavailable'
            deleg = 'available' if any(r['session_id'] in s.meta for r in rs) else 'unavailable'
        elif kind == 'claude-code':
            tools = 'available' if len(s.results) > s.hermes_results else ('not loaded: pass --source claude-code or all'
                                                                           if s.source == 'hermes' else 'unavailable')
            deleg = 'unavailable'
        else:
            tools, deleg = 'unavailable', 'unavailable'
        out[kind] = dict(calls=len(rs), token_usage=level(len(known), len(rs)), cache_accounting=level(len(cache), len(rs)),
                         tool_attribution=tools, delegation=deleg,
                         failed_calls=(('available' if s.failed else 'none recorded (observer hook)') if kind == 'hermes' else 'unavailable'),
                         verified_outcomes='available' if s.tasks else 'not recorded',
                         provider_billing='not established')
    return out


# ---- finding constructor -------------------------------------------------------------------------------------------

def _fid(rule, *parts):
    return f"{rule}-{hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:6]}"


# What each finding kind asks of the reader. Mapped from TIERS; `status` stays for compatibility.
KINDS = ('actionable', 'investigation', 'observation', 'evidence_collection', 'verified_improvement')
KIND_OF = dict(verified='verified_improvement', investigate='actionable', experiment='investigation',
               observation='observation', collect_evidence='evidence_collection')
# Declared per rule (or 'R04:<association>'): (possible cause, alternative explanations, intervention risk).
# The cause is a hypothesis unless the rule's data supports it; UNIDENTIFIED rules cannot name a mechanism from the ledger.
META = {
    'R01': ('Large tool results enter the context and are re-sent on every later call until a compaction.',
            ['The results were needed for the task', 'Few large results dominate: one tool setting, not a habit'], 'medium'),
    'R02': ('The agent re-reads a file instead of relying on the earlier read in context.',
            ['The file changed between reads (identical size does not prove identical content)', 'A verification re-read after an edit'], 'low'),
    'R03': ('The history is rewritten or grows faster than the provider can serve it from cache, so most input is re-sent uncached.',
            ['The task needs a large context', 'Long sessions are the hardest tasks', 'The cache expired during idle time'], 'high'),
    'R04:idle': ('Sessions went idle past the provider\'s cache lifetime, so the next call rewrote the prefix.',
                 ['The cache lifetime differs from the assumed 5 minutes', 'Gaps were waiting for a user, not a scheduling choice'], 'medium'),
    'R04:context_rewrite': ('Compaction or pruning shortened the history, which broke the cached prefix.',
                            ['A model or toolset change was involved', 'Compaction protects quality in long sessions'], 'medium'),
    'R04:unexplained': ('Not identified from the ledger: something earlier in the prompt changed between calls.',
                        ['Injected memory or files', 'System prompt or tool-schema changes', 'Provider-side cache eviction'], 'low'),
    'R05': ('Usage is concentrated in one model; whether another model would do the work as well is not known.',
            ['The dominant model is dominant because it suits the tasks', 'Task difficulty differs between models'], 'high'),
    'R06': ('Not identified: each delegated child re-injects its own context, but whether that was necessary is unknown.',
            ['Delegation improved quality or speed', 'Children did work the parent could not'], 'high'),
    'R07': ('Not identified until the dominant error type is inspected (rate limits, timeouts and context overflow differ).',
            ['A provider outage', 'Hook visibility: only failures the observer saw are counted'], 'low'),
    'R08': ('Not identified: the outlier may be more work, a changed workload or a configuration change.',
            ['More successful work also looks unusual', 'Too little baseline history'], 'low'),
    'R09': ('Background or scheduled work used the configured window while interactive work needed room.',
            ['The configured budget is lower than the real provider limit'], 'medium'),
    'R10': ('The two profiles may differ in configuration, or only in task difficulty.',
            ['Task mix', 'Several profiles compared: one gap can appear by chance'], 'high'),
    'R12': ('The compression arm met its predeclared margin on the experiment suite.',
            ['The suite does not represent all work'], 'medium'),
}
UNIDENTIFIED = frozenset(('R04:unexplained', 'R06', 'R07', 'R08'))
RISKS = ('low', 'medium', 'high')


def _mkey(rule, scope):
    return f"{rule}:{scope['association']}" if rule == 'R04' and scope.get('association') else rule


def finding(rule, key, *, category, title, status, level, scope, observation, impact, action, reason, tradeoffs,
            verification, limitations, inspect, sessions=(), mech=()):
    assert status in TIERS and level in LEVELS
    cause, alts, risk = META[_mkey(rule, scope)]
    kind = KIND_OF[status]
    return dict(id=_fid(rule, key), rule=rule, category=category, title=title, status=status, kind=kind, evidence_level=level,
                scope=scope, observation=observation, impact=dict(impact, additive=False),
                recommendation=dict(action=action, reason=reason, tradeoffs=list(tradeoffs)),
                possible_cause=cause, alternative_explanations=list(alts),
                intervention_risk='low' if kind in ('observation', 'evidence_collection') else risk,
                verification=verification, limitations=list(limitations), inspect=list(inspect),
                overlaps_with=[], _sessions=sorted(set(sessions)), _mech=sorted(set(mech)))


def _tier_by_share(share):
    return 'investigate' if share is not None and share >= SIGNIFICANT_SHARE else 'observation'


def experiment(method, baseline, treatment, metric='weighted_units_per_verified_success', commands=(), confounders=()):
    """A suggested controlled comparison. Never run automatically; any quota-consuming run needs `--confirm`."""
    return dict(method=method, baseline=baseline, treatment=treatment,
                workload='the same task suite for both arms (tokenscope eval suite), interleaved blocks',
                outcome_measure='pass/fail recorded per task (tokenscope outcome run / eval)',
                success_metric=metric, quality_requirement='predeclared non-inferiority margin on pass rate',
                confounders=list(confounders) or ['task mix', 'model or agent version changes', 'cache warmth', 'time of day'],
                commands=list(commands), automatic=False)


# ---- rules ---------------------------------------------------------------------------------------------------------

def r01_tool_output(s):
    if not s.results:
        return []
    by = defaultdict(list)
    for r in s.results:
        by[attrib.tool_group(r['tool'])].append(r)
    all_reread = sum(r['chars'] // 4 * r['later_calls'] for r in s.results)
    reread_of = {t: sum(r['chars'] // 4 * r['later_calls'] for r in rs) for t, rs in by.items()}
    volume = [t for t, rs in by.items() if len(rs) >= R01_VOLUME_MIN_N and s.input_total and reread_of[t] >= R01_INPUT_SHARE * s.input_total
              and sum(r['chars'] // 4 for r in rs) / len(rs) >= R01_MEAN_MIN]
    volume = set(sorted(volume, key=lambda t: (-reread_of[t], t))[:R01_MAX_VOLUME])
    out = []
    for tool, rs in sorted(by.items()):
        big = [r for r in rs if r['chars'] // 4 >= BIG_RESULT]
        reread = reread_of[tool]
        if len(big) < R01_MIN_BIG and tool not in volume:
            continue
        focus = big if len(big) >= R01_MIN_BIG else rs
        exposure = sum(r['chars'] // 4 * r['later_calls'] for r in focus)
        upper = any(not r['bounded'] for r in focus)
        unref = [r for r in big if r.get('unreferenced')]
        share = _share(exposure, s.input_total)
        out.append(finding(
            'R01', tool, category='tool_output',
            title=f'Large results from {clean(tool)}' if len(big) >= R01_MIN_BIG else f'{clean(tool)} output is a large share of re-sent context',
            # volume alone, measured only as an upper bound, mostly restates long sessions (R03): an observation
            status=_tier_by_share(share) if len(big) >= R01_MIN_BIG or not upper else 'observation',
            level='inferred' if unref else 'observed', scope=dict(source=s.source, tool=clean(tool)),
            observation=dict(calls=len(rs), results_over_threshold=len(big), threshold_est_tokens=BIG_RESULT,
                             estimated_result_tokens=sum(r['chars'] // 4 for r in focus),
                             largest_result_est_tokens=max(r['chars'] // 4 for r in rs),
                             mean_result_est_tokens=round(sum(r['chars'] // 4 for r in rs) / len(rs)),
                             estimated_reread_tokens=exposure, reread_is_upper_bound=upper,
                             share_of_all_reread=_share(reread, all_reread),
                             unreferenced_large_results_heuristic=len(unref), window_days=s.days),
            impact=dict(metric='estimated_context_exposure_tokens', value=exposure,
                        qualifier='upper_bound' if upper else 'estimate', share_of_window_input=share,
                        basis='result chars/4 x later assistant turns; not provider token accounting; '
                              'cache reads of this context are already discounted in weighted units'),
            action='Narrow or paginate this tool\'s output (offsets, filters, result limits, targeted queries) before it enters context.',
            reason='Large results stay in context and are re-sent on later calls'
                   + ('; some were never referenced again (heuristic)' if unref else ''),
            tradeoffs=['A narrower result can omit information the task needed, causing extra calls'],
            verification=experiment('paired_configuration_comparison', 'current tool settings',
                                    'result-size limit or narrower query for this tool',
                                    commands=['tokenscope tools --json', 'tokenscope eval --help']),
            limitations=['Token footprint estimated from characters (chars/4)',
                         'Re-read volume is an upper bound when no compaction boundary followed the result',
                         'A large result can be necessary; size alone does not show waste'],
            inspect=['tokenscope tools', 'tokenscope waste'],
            sessions=[r['session'] for r in focus]))
    return out


def r02_repeated_reads(s):
    groups = defaultdict(list)
    for r in s.results:
        if r['tool'] in attrib.READ_TOOLS and r['path']:
            groups[(r['session'], r['path'])].append(r)
    same, diff, across, files, sess = [], 0, 0, set(), set()
    for (sid, path), rs in groups.items():
        rs.sort(key=lambda r: r['ts'] or 0)
        for a, b in zip(rs, rs[1:]):
            if a['bounded']:  # a compaction boundary follows the earlier read, maybe before this one: a legitimate re-read
                across += 1
            elif a['chars'] != b['chars']:  # a different slice, or the file changed
                diff += 1
            else:
                same.append(b)
                files.add((sid, path))
                sess.add(sid)
    if len(same) < R02_MIN_REPEATS:
        return []
    extra = sum(r['chars'] // 4 for r in same)
    exposure = sum(r['chars'] // 4 * r['later_calls'] for r in same)
    share = _share(exposure, s.input_total)
    worst = max(sorted(files), key=lambda k: len(groups[k]))  # sorted first: ties resolve the same way every run
    return [finding(
        'R02', 'reads', category='repeated_reads', title='The same file is read again with identical size in one session',
        status=_tier_by_share(share), level='inferred', scope=dict(source=s.source, tool='read_file'),
        observation=dict(identical_size_repeats=len(same), files=len(files), sessions=len(sess),
                         different_size_repeats_excluded=diff, possibly_across_compaction_excluded=across,
                         extra_read_est_tokens=extra, estimated_reread_tokens=exposure,
                         worst_file=clean(re.split(r'[\\/]', worst[1] or '')[-1]),  # base name only, / or \ paths
                         worst_reads=len(groups[worst]), window_days=s.days),
        impact=dict(metric='estimated_context_exposure_tokens', value=exposure, qualifier='upper_bound',
                    share_of_window_input=share, basis='repeat chars/4 x later turns; identical size is not proof the content was unchanged'),
        action='Re-use the earlier read, or read only the needed lines (offsets, grep, code search) when revisiting a file.',
        reason='Identical-size reads of one file in one session, with no compaction boundary between, often repeat context already present',
        tradeoffs=['A re-read after an edit or for verification is legitimate; identical size cannot rule that out'],
        verification=experiment('before_after_with_outcomes', 'current read pattern', 'targeted reads / code search',
                                commands=['tokenscope profile', 'tokenscope outcome run --help']),
        limitations=['Potential inefficiency, not confirmed waste', 'Read offsets/limits are not recorded; different slices of equal size look identical',
                     'Token sizes estimated from characters (chars/4)'],
        inspect=['tokenscope profile', 'tokenscope waste'], sessions=sess)]


def _main_calls(rows):
    return sorted((r for r in rows if r['kind'] == 'main' and r['input_tokens'] is not None),
                  key=lambda r: (r['started_at'] or 0, r['ended_at'] or 0))


def _r03_session(calls, caps, soon):
    """Per-call metrics for one session; capacity and pressure are resolved per call (model switches, capacity changes)."""
    res = [modelcaps.resolve(caps, r['model']) for r in calls]
    pressure = [r['input_tokens'] / c if c else None for r, (c, _) in zip(calls, res)]
    cached = [r for r in calls if r['cached_input_tokens'] is not None]
    rebuilds = drops = 0
    for a, b in zip(calls, calls[1:]):
        drops += b['input_tokens'] < DROP * a['input_tokens']
        gap = b['started_at'] - (a['ended_at'] or a['started_at'])
        if (a['model'] or '') == (b['model'] or '') and gap <= IDLE and b['cached_input_tokens'] is not None \
                and b['cached_input_tokens'] < 0.5 * a['input_tokens']:
            rebuilds += 1  # same model, no idle gap, prefix not read back: history was rewritten
    n, first, last = len(calls), calls[0]['input_tokens'], calls[-1]['input_tokens']
    tot = sum(r['input_tokens'] for r in cached)
    m = dict(calls=n, first_input=first, peak_input=max(r['input_tokens'] for r in calls), last_input=last,
             growth_per_call=round((last - first) / (n - 1)), drops=drops, rebuilds=rebuilds, rebuild_rate=round(rebuilds / (n - 1), 3),
             uncached_share=_share(sum(r['input_tokens'] - r['cached_input_tokens'] for r in cached), tot),
             cache_write_tokens=sum(r['cache_write_tokens'] or 0 for r in cached),
             peak_pressure=max((p for p in pressure if p is not None), default=None),
             capacity_sources=sorted({lab for _, lab in res}))
    hot = [r for r, p in zip(calls, pressure) if p is not None and p >= R03_PRESSURE]
    over = [r for r in calls if r['input_tokens'] >= soon]
    unc = lambda rs: _share(sum(r['input_tokens'] - r['cached_input_tokens'] for r in rs if r['cached_input_tokens'] is not None),
                            sum(r['input_tokens'] for r in rs if r['cached_input_tokens'] is not None))
    trig = []
    if len(hot) >= R03_MIN_CALLS and (unc(hot) or 0) >= R03_UNCACHED:
        trig.append('pressure_uncached')  # >= 10 calls at >= 50% of their own model's capacity, mostly uncached
    if (m['uncached_share'] or 0) >= R03_UNCACHED and m['rebuild_rate'] >= R03_REBUILD_RATE \
            and last >= R03_GROWTH_RATIO * first and m['growth_per_call'] >= R03_MIN_GROWTH:
        trig.append('growth_rewrites')  # growing fast while the cached prefix keeps breaking; independent of capacity
    if not trig and len(over) >= R03_MIN_CALLS and any(lab == modelcaps.UNKNOWN for _, lab in res) \
            and (unc(over) or 0) >= R03_UNCACHED:
        trig.append('configured_threshold_only')  # capacity unknown: weaker evidence, labelled as such
    m.update(pressure_calls=len(hot), threshold_calls=len(over), uncached_share_pressure_calls=unc(hot))
    return m, trig, over


def r03_context_growth(s):
    soon, cap = s.limits['soon'], s.limits['cap']
    hits, carried_w, carried_tok, read_tok, nover = [], 0.0, 0, 0, 0
    for sid, rs in s.by_session.items():
        calls = _main_calls(rs)
        if len(calls) < R03_MIN_CALLS:
            continue
        m, trig, over = _r03_session(calls, s.caps, soon)
        if not trig:
            continue
        carried_w += sum(s.w[id(r)] or 0 for r in calls)
        carried_tok += sum(r['input_tokens'] for r in over)
        read_tok += sum(r['cached_input_tokens'] or 0 for r in over)
        nover += len(over)
        hits.append(dict(session=sources.sid8(sid), profile=clean(rs[0]['profile']), triggers=trig,
                         hours=round(((calls[-1]['ended_at'] or calls[-1]['started_at']) - calls[0]['started_at']) / 3600, 1),
                         calls_over_threshold=len(over), context_drops=m['drops'], _sid=sid, **m))
    if not hits:
        return []
    hits.sort(key=lambda h: (h['triggers'] == ['configured_threshold_only'], -h['rebuilds'], h['session']))
    share = _share(carried_w, s.weighted_total)
    profiles = sorted({h['profile'] for h in hits})
    done = [e for e in s.experiments if e[1] and any(c.get('recommended') for c in e[1]['comparisons'])]
    counts = {t: sum(t in h['triggers'] for h in hits) for t in ('pressure_uncached', 'growth_rewrites', 'configured_threshold_only')}
    weak = all(h['triggers'] == ['configured_threshold_only'] for h in hits)
    return [finding(
        'R03', 'context', category='context_growth',
        title='Context is growing or being re-sent uncached' if not weak else 'Large uncached context, capacity unknown (configured threshold only)',
        status=_tier_by_share(share), level='inferred' if weak else 'observed', scope=dict(source=s.source, profiles=profiles),
        observation=dict(sessions=len(hits), triggers=counts, capacity_sources={
                             lab: sum(lab in h['capacity_sources'] for h in hits) for lab in (modelcaps.EXPLICIT, modelcaps.RECORDED, modelcaps.UNKNOWN)},
                         trigger_basis='the metric that fired is in each top session\'s `triggers`; absolute token count alone never fires',
                         calls_over_threshold=nover, threshold_tokens=soon, configured_cap=cap, input_tokens_in_those_calls=carried_tok,
                         cache_read_share_of_those_calls=_share(read_tok, carried_tok),
                         context_drops_observed=sum(h['context_drops'] for h in hits),
                         top_sessions=[{k: v for k, v in h.items() if k != '_sid'} for h in hits[:5]], window_days=s.days),
        impact=dict(metric='weighted_units', value=round(carried_w), qualifier='observed', share_of_window_weighted=share,
                    basis='weighted units (proxy, not billing) of the flagged sessions\' calls; not an avoidable amount'),
        action='For these profiles, find what rewrites the history (pruning, injected context, history edits) and compare a steadier prefix or a hand-off with continuing, on the same tasks.',
        reason='Triggered by growth, cache rewrites or capacity pressure with mostly uncached input, not by token count; a large stable cached context is not flagged',
        tradeoffs=['A hand-off loses context and starts a new cache (a cache write)', 'Task continuity can suffer; quality must be checked'],
        verification=experiment('paired_configuration_comparison', 'continue long sessions', 'steadier prefix, hand-off note, or a compression arm',
                                commands=['tokenscope compress-experiment --help', 'tokenscope context'],
                                confounders=['long sessions are often the hardest tasks', 'cache warmth', 'task mix']),
        limitations=['Capacity comes only from limits.json `context_windows` or Hermes\' recorded context_length_cache; exact model names, never inferred',
                     'configured_threshold_only triggers use the meter threshold, not the provider window: lower evidence',
                     'Large context can be necessary for the task',
                     'No completed compression experiment' if not done else 'See the compression experiment finding'],
        inspect=['tokenscope profile', 'tokenscope context'], sessions=[h['_sid'] for h in hits],
        # sessions where a non-weak trigger fired: the data a declared R03-R04 relationship is checked against
        mech=[h['_sid'] for h in hits if set(h['triggers']) - {'configured_threshold_only'}])]


def r04_cache_rebuilds(s):
    groups = dict(idle=[], model_switch=[], context_drop=[], context_rewrite=[], unexplained=[], large_append=[])
    for sid, rs in s.by_session.items():
        calls = _main_calls(rs)
        for i, gap, idle in profile._rebuilds(calls):
            a, b = calls[i - 1], calls[i]
            if (b['cached_input_tokens'] or 0) >= APPEND * a['input_tokens']:
                kind = 'large_append'  # the whole earlier prefix was read from cache: new content, not a rebuild
            else:
                kind = ('idle' if idle else 'model_switch' if (a['model'] or '') != (b['model'] or '')
                        else 'context_drop' if b['input_tokens'] < DROP * a['input_tokens']
                        # context shrank a little and the cached prefix broke: history was rewritten (compaction/pruning)
                        else 'context_rewrite' if b['input_tokens'] < a['input_tokens'] else 'unexplained')
            groups[kind].append((sid, b['cache_write_tokens'] or 0))
    total = sum(len(v) for k, v in groups.items() if k != 'large_append')
    if total < R04_MIN_REBUILDS:
        return []
    counts = {k: dict(rebuilds=len(v), cache_write_tokens=sum(t for _, t in v)) for k, v in groups.items()}
    out = []
    specs = (
        ('idle', 'Large cache writes follow idle gaps',
         'Batch related work, or hand off before leaving a session idle past the cache lifetime.',
         'Large cache writes followed gaps over 5 minutes; some providers expire prompt caches after about 5 minutes by default (e.g. Anthropic)',
         ['Batching can delay interactive work', 'A hand-off also writes a new cache'],
         'Idle gap is an association; expiry is not recorded by the provider here'),
        ('context_rewrite', 'Context compaction or pruning keeps rewriting cached history',
         'Check how often this agent compresses context or prunes old tool output; fewer, larger compactions '
         'rebuild the cache fewer times.',
         'The prompt shrank slightly and most of the earlier prefix was no longer read from cache, as when middle '
         'turns or old tool outputs are summarised or removed',
         ['Compacting less often keeps more context per call', 'Compaction may be protecting quality in long sessions'],
         'Mechanism inferred from token counts; the agent\'s compaction events are not recorded in the ledger'),
        ('unexplained', 'The cached prompt prefix breaks without an idle gap, model switch or context change',
         'Look for what rewrites earlier context between calls: context pruning, injected memory or files, system prompt, '
         'toolset or tool-schema changes.',
         'Less than 90% of the previous context was read from cache, with no gap, model change or large context drop',
         ['Some prefix changes are intended (new tools, updated instructions)'],
         'Cause is inferred; `tokenscope cachebust on` (opt-in, digests only) can name the changed segment on later calls'),
    )
    for kind, title, action, reason, trade, lim in specs:
        g = groups[kind]
        if len(g) < R04_MIN_REBUILDS:
            continue
        tok = sum(t for _, t in g)
        share = _share(tok, s.input_total)
        out.append(finding(
            'R04', kind, category='cache_rebuilds', title=title, status=_tier_by_share(share),
            level='observed' if kind == 'idle' else 'inferred', scope=dict(source=s.source, association=kind),
            observation=dict(rebuilds=len(g), cache_write_tokens=tok, sessions=len({sid for sid, _ in g}),
                             all_rebuilds_by_association=counts, rebuild_min_tokens=profile.REBUILD_MIN, window_days=s.days),
            impact=dict(metric='cache_write_tokens', value=tok, qualifier='observed', share_of_window_input=share,
                        basis='ledger cache-write tokens of the rebuilding calls; the write would partly recur under any alternative'),
            action=action, reason=reason, tradeoffs=trade,
            verification=experiment('before_after_with_outcomes', 'current working pattern', R04_TREATMENT[kind],
                                    metric='cache_write_tokens per verified success',
                                    commands=['tokenscope waste', 'tokenscope cachebust on'],
                                    confounders=['workload changes between periods', 'model or agent upgrades']),
            limitations=[lim, 'Routes that do not report cache writes are not counted'],
            inspect=['tokenscope waste', 'tokenscope profile', 'tokenscope cachebust'],
            sessions=[sid for sid, _ in g]))
    return out


def r05_model_allocation(s):
    by = defaultdict(float)
    for r in s.rows:
        if s.w[id(r)] is not None:
            by[breakdown._model(r, s.meta)] += s.w[id(r)]
    if not by or not s.weighted_total:
        return []
    model, w = max(sorted(by.items()), key=lambda kv: kv[1])
    share = w / s.weighted_total
    if share < 0.5:
        return []
    obs = dict(dominant_model=clean(model), share_of_weighted=round(share, 4), models=len(by),
               outcome_tasks_joined=len(s.joined), min_tasks=MIN_TASKS, window_days=s.days)
    common = dict(category='model_allocation', scope=dict(source=s.source, model=clean(model)),
                  inspect=['tokenscope counterfactual --help', 'tokenscope route simulate --help', 'tokenscope route recommend --help'])
    verify = experiment('paired_configuration_comparison', f'current model ({clean(model)})', 'a cheaper model on the same task types',
                        commands=['tokenscope counterfactual --help', 'tokenscope route recommend --help', 'tokenscope eval --help'],
                        confounders=['task difficulty differs between models', 'retries and output length change with the model',
                                     'a model switch rebuilds the cache'])
    if len(s.joined) < MIN_TASKS:
        return [finding('R05', model, title=f'{clean(model)} carries most usage; no quality evidence to change it',
                        status='collect_evidence', level='insufficient_evidence', observation=obs,
                        impact=dict(metric='weighted_units', value=round(w), qualifier='observed', share_of_window_weighted=round(share, 4),
                                    basis='usage share only; says nothing about whether another model would do the work as well'),
                        action='Do not change routing on this evidence. Record task outcomes, then run counterfactual and route recommend.',
                        reason=f'Only {len(s.joined)} verified tasks joined to usage (need {MIN_TASKS})',
                        tradeoffs=['A cheaper model can need more retries or fail more often'], verification=verify,
                        limitations=['Usage share is not evidence of inefficiency', 'Weighted units are a proxy, not billing'], **common)]
    from . import counterfactual
    try:
        cf = counterfactual.compare(s.tasks, s.rows, s.meta, s.mult, quality_target=None, resamples=500)
    except Exception:  # noqa: BLE001 - counterfactual input errors leave the finding at 'collect evidence'
        cf = None
    cheaper = [b for b in (cf or {}).get('targets', []) if str(b.get('verdict', '')).startswith('cheaper per verified success')]
    if not cheaper:
        return [finding('R05', model, title=f'{clean(model)} carries most usage; outcome data shows no bounded cheaper alternative',
                        status='observation', level='insufficient_evidence', observation=dict(obs, counterfactual_targets=len((cf or {}).get('targets', []))),
                        impact=dict(metric='weighted_units', value=round(w), qualifier='observed', share_of_window_weighted=round(share, 4),
                                    basis='usage share; counterfactual ranges overlap or quality is unknown'),
                        action='Keep the current allocation; a controlled experiment is needed before any change.',
                        reason='No target model is cheaper per verified success with bounded intervals',
                        tradeoffs=['Keeping the allocation forgoes a possible saving that is not yet measurable'], verification=verify,
                        limitations=['Historical tasks per model differ in kind and difficulty'], **common)]
    best = cheaper[0]
    return [finding('R05', model, title=f'Simulation: {clean(best["target"])} could be cheaper per verified success than current work',
                    status='experiment', level='simulated', observation=dict(obs, target=clean(best['target']), verdict=best['verdict'],
                                                                             target_tasks=best.get('target_tasks')),
                    impact=dict(metric='weighted_units_per_verified_success', value=(best.get('per_success') or {}).get('point'),
                                qualifier='simulated', share_of_window_weighted=None,
                                basis='counterfactual re-pricing with the target\'s own observed pass rate; not a measured saving'),
                    action='Run a controlled experiment on matched task types before changing routing.',
                    reason='The target\'s observed pass rate comes from different tasks; the routing gate does not prove transfer',
                    tradeoffs=['Quality on these tasks is unverified'], verification=verify,
                    limitations=['Simulated, not measured', 'Selection bias: models were chosen for different tasks'], **common)]


def r06_delegation(s):
    child_w, parents, n = 0.0, defaultdict(int), 0
    for sid, rs in s.by_session.items():
        parent = (s.meta.get(sid) or {}).get('parent')
        if parent:
            n += 1
            parents[parent] += 1
            child_w += sum(s.w[id(r)] or 0 for r in rs)
    share = _share(child_w, s.weighted_total)
    if n < R06_MIN_CHILDREN or (share or 0) < R06_MIN_SHARE:
        return []
    return [finding(
        'R06', 'delegation', category='delegation', title='Delegated subagent sessions carry a large share of usage',
        status='observation', level='observed', scope=dict(source=s.source),
        observation=dict(child_sessions=n, parent_sessions=len(parents), max_children_per_parent=max(parents.values()),
                         child_weighted=round(child_w), share_of_weighted=share, window_days=s.days),
        impact=dict(metric='weighted_units', value=round(child_w), qualifier='observed', share_of_window_weighted=share,
                    basis='usage of child sessions; overhead is observed, whether it was necessary is not'),
        action='Compare single-agent and delegated runs of the same task types before changing orchestration.',
        reason='Delegation re-injects context into each child; it can also improve quality, which this data cannot show',
        tradeoffs=['Less delegation can lower quality or lengthen tasks'],
        verification=experiment('paired_configuration_comparison', 'current delegation', 'single agent or fewer specialists',
                                commands=['tokenscope eval --help', 'tokenscope outcomes --by profile']),
        limitations=['Similar token use by two agents does not show duplicate work',
                     'Delegation metadata comes from Hermes state.db only'],
        inspect=['tokenscope sessions', 'tokenscope outcomes --by profile'],
        sessions=[sid for sid in s.by_session if (s.meta.get(sid) or {}).get('parent')])]


def r07_failures(s):
    main = sum(r['kind'] == 'main' for r in s.rows) + len(s.failed)
    retried = [r for r in s.rows if (r.get('retry_count') or 0) > 0]
    share = _share(len(s.failed), main)
    failed_tasks = [t for t in s.joined if not t['passed']]
    if not ((len(s.failed) >= R07_MIN_FAILED and (share or 0) >= R07_MIN_SHARE) or len(failed_tasks) >= 5):
        return []
    types = defaultdict(int)
    for r in s.failed:
        types[clean(r.get('error_type') or 'unknown', 40)] += 1
    top = sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    fw = sum(t['cost'] for t in failed_tasks)
    return [finding(
        'R07', 'failures', category='failures', title='Failed model calls recur',
        status='investigate' if (share or 0) >= 0.05 else 'observation', level='observed', scope=dict(source=s.source),
        observation=dict(failed_calls=len(s.failed), share_of_main_calls=share, top_error_types=[dict(type=k, calls=v) for k, v in top],
                         successful_calls_after_retries=len(retried), failed_tasks=len(failed_tasks),
                         weighted_on_failed_tasks=round(fw) if failed_tasks else None, window_days=s.days),
        impact=dict(metric='failed_calls', value=len(s.failed), qualifier='observed', share_of_window_input=None,
                    basis='calls the observer saw fail; their token usage is usually unknown, not zero'),
        action='Look at the most common error type first (rate limits, timeouts, context overflow) before changing models.',
        reason='Repeated failures cost time and sometimes tokens, and can hide a configuration problem',
        tradeoffs=['Changing configuration before the cause is known can hide the real error'],
        verification=experiment('before_after_with_outcomes', 'current configuration', 'fix for the top error type',
                                               metric='failed calls per verified success', commands=['tokenscope latency']),
        limitations=['Only failures the observer hook saw; provider-internal retries are invisible',
                     'Usage of failed calls is mostly unknown, so their cost is not counted'],
        inspect=['tokenscope latency', 'tokenscope anomalies'])]


def r08_anomalies(s):
    try:
        a = anomalies.report(s.all_rows, s.meta, s.now, s.days, s.mult, covered_from=s.start)
    except Exception:  # noqa: BLE001 - anomalies with too little data must not break the report
        return []
    alerts = a.get('alerts') or []  # zero/near-zero baselines are already abstained or labelled new_activity centrally
    if not alerts:
        return []
    days = [x for x in alerts if x['scope'] == 'day']
    sess = [x for x in alerts if x['scope'] == 'session']
    metrics = defaultdict(int)
    for x in alerts:
        metrics[x['metric']] += 1
    sid_of = {sources.sid8(sid): sid for sid in s.by_session}
    return [finding(
        'R08', 'anomalies', category='anomalies', title='Some sessions or days are unusual against your own baseline',
        status='observation', level='observed', scope=dict(source=s.source),
        observation=dict(day_alerts=len(days), session_alerts=len(sess), new_activity_alerts=sum(x.get('state') == 'new_activity' for x in alerts), by_metric=dict(sorted(metrics.items())),
                         top=[dict(scope=x['scope'], key=clean(x['key']), metric=x['metric'], value=x['value'],
                                   baseline_median=x['baseline_median'], score=x['score'], state=x.get('state')) for x in alerts[:5]],
                         method=a.get('method'), threshold=a.get('threshold'),
                         metrics_not_scored=(a.get('summary') or {}).get('metrics_not_scored'), window_days=s.days),
        impact=dict(metric='alerts', value=len(alerts), qualifier='observed', share_of_window_input=None,
                    basis='robust z-score outliers; unusual is not the same as wasteful'),
        action='Open the flagged sessions and check whether the extra use matched extra work.',
        reason='An outlier against your own history is a place to look first',
        tradeoffs=['An outlier can be legitimate work; reacting to it can cut useful use'],
        verification=dict(method='inspection', commands=['tokenscope anomalies', 'tokenscope profile --session <id>'], automatic=False),
        limitations=['No workload or outcome normalisation: more successful work also looks unusual',
                     'Day-level metrics need enough covered history; unscored metrics are listed'],
        inspect=['tokenscope anomalies'], sessions=[sid_of[x['key']] for x in sess if x['key'] in sid_of])]


def r09_budgets(s):
    if not s.route_limits:
        return []
    w = attrib.windows_report(s.rows, s.now, multipliers=s.mult, meta=s.meta, route_limits=s.route_limits)
    hot = []
    for route, spans in sorted(w['routes'].items()):
        for span, v in sorted(spans.items()):
            pct = v.get('pct_of_limit')
            if isinstance(pct, (int, float)) and pct >= 80:
                hot.append(dict(route=clean(route), window=span, pct_of_limit=pct, used=v['used'], limit=v['limit'],
                                lower_bound=v.get('lower_bound', False)))
    if not hot:
        return []
    return [finding(
        'R09', 'budgets', category='budget_pressure', title='A configured usage budget is nearly used',
        status='investigate', level='observed', scope=dict(source=s.source, routes=sorted({h['route'] for h in hot})),
        observation=dict(windows=hot, interactive_reserve=w['interactive_reserve'], window_days=s.days),
        impact=dict(metric='pct_of_configured_limit', value=max(h['pct_of_limit'] for h in hot), qualifier='observed',
                    share_of_window_input=None, basis='your own limits.json budget in weighted units; not the provider\'s subscription limit'),
        action='Check which background or scheduled work used the window, and keep room for interactive work.',
        reason='The rolling window is close to the budget you configured',
        tradeoffs=['Deferring background work delays its results'],
        verification=dict(method='monitoring', commands=['tokenscope windows', 'tokenscope check'], automatic=False),
        limitations=['Provider subscription limits are not visible to TokenScope', 'Weighted units are a proxy, not billing'],
        inspect=['tokenscope windows', 'tokenscope check'])]


def r10_quality(s):
    if len(s.joined) < MIN_TASKS:
        return [finding(
            'R10', 'quality', category='quality_adjusted', title='Quality-adjusted efficiency cannot be established yet',
            status='collect_evidence', level='insufficient_evidence', scope=dict(source=s.source),
            observation=dict(outcome_tasks=len(s.tasks), joined_tasks=len(s.joined), min_tasks=MIN_TASKS, window_days=s.days),
            impact=dict(metric='joined_tasks', value=len(s.joined), qualifier='observed', share_of_window_input=None,
                        basis='tasks with a recorded pass/fail joined to their calls'),
            action='Record outcomes for real tasks (tests, checks) so cost per verified success can be compared.',
            reason='Without outcomes, fewer tokens cannot be told apart from worse work',
            tradeoffs=['Recording outcomes costs test runs and discipline before it pays back'],
            verification=dict(method='evidence_collection',
                                            commands=['tokenscope outcome run --id <task> -- <test command>', 'tokenscope outcomes'],
                                            automatic=False),
            limitations=['Outcomes must be recorded by a check, never inferred from model output'],
            inspect=['tokenscope outcomes'])]
    g = outcomes.grouped(s.joined, 'profile', resamples=500)
    ok = [x for x in g['groups'] if x['joined'] >= R10_MIN_GROUP and x['weighted_per_success_ci95']
          and len(x['weighted_per_success_ci95']) == 2 and x['group'] not in ('mixed', 'unjoined', 'unknown usage')]
    pairs = [(hi, lo) for hi in ok for lo in ok if hi['weighted_per_success_ci95'][0] > lo['weighted_per_success_ci95'][1]
             and lo['weighted_per_success']]
    if not pairs:
        return []
    hi, lo = max(pairs, key=lambda p: (p[0]['weighted_per_success'] / p[1]['weighted_per_success'], p[0]['group']))
    return [finding(
        'R10', ('quality', hi['group'], lo['group']), category='quality_adjusted',
        title=f'{clean(hi["group"])} uses more per verified success than {clean(lo["group"])}',
        status='experiment', level='inferred', scope=dict(source=s.source, profiles=[clean(hi['group']), clean(lo['group'])]),
        observation=dict(groups=[{k: x[k] for k in ('group', 'joined', 'pass_rate', 'pass_rate_wilson95', 'weighted_per_success',
                                                    'weighted_per_success_ci95')} for x in (hi, lo)], comparisons=len(ok) * (len(ok) - 1) // 2,
                         window_days=s.days),
        impact=dict(metric='weighted_units_per_verified_success', value=hi['weighted_per_success'], qualifier='observed',
                    share_of_window_input=None, basis='bootstrap 95% intervals do not overlap; different tasks per profile'),
        action='Run both configurations on the same task suite before moving work between them.',
        reason='Profiles usually do different kinds of work, so the gap may be task difficulty, not configuration',
        tradeoffs=['Moving work to the cheaper profile may lower quality on tasks it was not built for'],
        verification=experiment('paired_configuration_comparison', clean(lo['group']), clean(hi['group']),
                                              commands=['tokenscope eval --help', 'tokenscope outcomes --by profile']),
        limitations=['Association, not causation', 'Several profiles compared: one gap can appear by chance'],
        inspect=['tokenscope outcomes --by profile'])]


def r12_compression(s):
    out = []
    for name, rep in s.experiments:
        if not rep:
            continue
        recs = {t: r for t, r in (rep.get('recommendations') or {}).items() if r}
        if not recs or rep.get('status') != 'complete':
            continue
        out.append(finding(
            'R12', name, category='context_compression', title=f'Experiment {clean(name)}: a compression arm passed its margin',
            status='verified', level='experimentally_verified', scope=dict(source=s.source, experiment=clean(name)),
            observation=dict(experiment=clean(name), baseline=clean(rep['baseline']), margin=rep['margin'],
                             recommended_by_task_type={clean(t): clean(r['arm']) for t, r in sorted(recs.items())}),
            impact=dict(metric='weighted_units_per_task', value=None, qualifier='experimental', share_of_window_input=None,
                        basis='paired experiment on its own suite; see tokenscope compress-experiment report'),
            action='Adopt the recommended arm for these task types after reading the experiment report; it is not enabled automatically.',
            reason='Non-inferior within the predeclared margin and cheaper with a bounded interval, on the experiment suite',
            tradeoffs=['Results hold for the experiment\'s task types and suite, not for all work'],
            verification=dict(method='completed_paired_experiment', automatic=False,
                              commands=[f'tokenscope compress-experiment report {name}'] if SAFE_NAME.fullmatch(name) else []),
            limitations=[clean(c, 160) for c in list(rep.get('caveats') or [])[:3]], inspect=['tokenscope compress-experiment list']))
    return out


RULES = (r01_tool_output, r02_repeated_reads, r03_context_growth, r04_cache_rebuilds, r05_model_allocation,
         r06_delegation, r07_failures, r08_anomalies, r09_budgets, r10_quality, r12_compression)


# ---- ranking and assembly ------------------------------------------------------------------------------------------

def _share_of(f):
    i = f['impact']
    v = i.get('share_of_window_input', i.get('share_of_window_weighted'))
    return v if isinstance(v, (int, float)) else -1.0


BASIS = ('observed', 'experimental', 'estimate', 'simulated', 'upper_bound')  # impact qualifiers, most measured first
ACTIONABILITY = ('actionable', 'verified_improvement', 'investigation', 'observation', 'evidence_collection')


def rank_key(f):
    """Lexicographic, no numeric score. Each dimension only orders findings that tie on every earlier one:
    1 evidence strength; 2 observed before estimated, simulated and upper-bound impact (a huge upper bound never
    outranks a smaller measured problem); 3 actionability (kind); 4 scope: more affected sessions first; 5 lower
    intervention risk; 6 outcome-backed before not; 7 findings that only support another finding's problem (overlap
    demotion); then share of the finding's own window total (shares of different totals are not one scale, so this
    is a late tie-break), rule and id for determinism."""
    outcome = f['evidence_level'] == 'experimentally_verified' or (f['rule'] in ('R05', 'R10') and f['evidence_level'] != 'insufficient_evidence')
    return (LEVELS.index(f['evidence_level']), BASIS.index(f['impact']['qualifier']), ACTIONABILITY.index(f['kind']),
            -len(f.get('_sessions') or ()), RISKS.index(f['intervention_risk']), not outcome, bool(f.get('_demoted')),
            -_share_of(f), f['rule'], f['id'])


OVERLAP = 0.5  # findings overlap when >= half of the smaller one's sessions are shared


def _mark_overlaps(fs):
    for a in fs:
        sa = set(a['_sessions'])
        a['overlaps_with'] = sorted(b['id'] for b in fs if b is not a and sa and b['_sessions']
                                    and len(sa & set(b['_sessions'])) >= OVERLAP * min(len(sa), len(b['_sessions'])))


# ---- grouping ------------------------------------------------------------------------------------------------------
# Findings are grouped into problems only through relations a rule declares AND the data supports. Overlapping
# sessions alone never imply a shared cause: undeclared overlap is only a `shared_observation`.
RELATIONS = ('confirmed_common_mechanism', 'likely_associated', 'shared_observation', 'independent')
CONFIRMABLE = frozenset([frozenset(('R03', 'R04:context_rewrite'))])  # growing context + a history rewritten, same sessions
ASSOCIABLE = frozenset(frozenset(p) for p in (('R01', 'R03'), ('R02', 'R03'), ('R01', 'R02'), ('R03', 'R04:idle'),
                                              ('R03', 'R04:unexplained'), ('R01', 'R04:context_rewrite')))
MECHANISM_TEXT = {'confirmed_common_mechanism': 'Long, growing sessions and cache rebuilds that rewrite history occur in the same sessions: '
                  'the history is being rewritten as the context grows (declared relationship, supported by the session data).'}


def _relation(a, b):
    """(relation, shared sessions) of b to a. Needs >= OVERLAP of the smaller session set shared, else independent."""
    sa, sb = set(a['_sessions']), set(b['_sessions'])
    n = len(sa & sb)
    if not n or n < OVERLAP * min(len(sa), len(sb)):
        return 'independent', n
    pair = frozenset((_mkey(a['rule'], a['scope']), _mkey(b['rule'], b['scope'])))
    if pair in CONFIRMABLE:
        r03, r04 = (a, b) if a['rule'] == 'R03' else (b, a)
        m = set(r03['_mech']) & set(r04['_sessions'])
        if m and len(m) >= OVERLAP * min(len(r03['_mech']), len(r04['_sessions'])):
            return 'confirmed_common_mechanism', n
    if pair in CONFIRMABLE or pair in ASSOCIABLE:
        return 'likely_associated', n
    return 'shared_observation', n


def _group(fs):
    """Group findings (already ranked): each joins the group of the primary it relates to most strongly, else starts
    its own. No chaining: members relate to their primary, never only to each other. Marks f['group'], f['group_relation'],
    f['_demoted'] and returns the groups, in primary rank order."""
    groups = []
    for f in fs:
        best = None
        for g in groups:
            rel, n = _relation(g['_primary'], f)
            if rel != 'independent' and (best is None or RELATIONS.index(rel) < RELATIONS.index(best[1])):
                best = (g, rel, n)
        if best:
            g, rel, n = best
            g['members'].append(dict(id=f['id'], relation=rel, shared_sessions=n))
            g['_findings'].append(f)
            f['group'], f['group_relation'], f['_demoted'] = g['id'], rel, True
        else:
            g = dict(id='G-' + f['id'].split('-')[1], _primary=f, _findings=[f], members=[])
            groups.append(g)
            f['group'], f['group_relation'], f['_demoted'] = g['id'], 'primary', False
    for g in groups:
        if not g['members']:
            g['_primary']['group_relation'] = 'independent'
    return groups


def _summarise(g):
    p, fs = g['_primary'], g['_findings']
    tied = [p] + [f for f, m in zip(fs[1:], g['members']) if m['relation'] in ('confirmed_common_mechanism', 'likely_associated')]
    confirmed = any(m['relation'] == 'confirmed_common_mechanism' for m in g['members'])
    key = _mkey(p['rule'], p['scope'])
    status = 'confirmed' if confirmed else 'unidentified' if key in UNIDENTIFIED or p['evidence_level'] == 'insufficient_evidence' else 'hypothesis'
    sessions = {s for f in fs for s in f['_sessions']}
    cause = p['possible_cause']
    if status == 'unidentified' and not cause.startswith('Not identified'):
        cause = 'Not established with the evidence available: ' + cause[0].lower() + cause[1:]
    scope = {}
    for f in fs:
        for k, v in f['scope'].items():
            scope.setdefault(k, set()).update(v if isinstance(v, list) else [v])
    alts = list(p['alternative_explanations'])
    if g['members'] and not confirmed:
        alts.append('The overlap may be coincidence: long sessions contain more of everything, so findings share sessions without sharing a cause')
    return dict(
        id=g['id'], title=p['title'], kind=p['kind'], primary=p['id'], members=g['members'], findings=[f['id'] for f in fs],
        scope={k: sorted(v) for k, v in sorted(scope.items())}, sessions_affected=len(sessions),
        # never stronger than the weakest evidence of the primary and the members it is tied to by a declared relation
        evidence_level=max((f['evidence_level'] for f in tied), key=LEVELS.index),
        observed=p['observation'], impact=p['impact'], why_it_matters=p['recommendation']['reason'],
        mechanism_status=status, possible_mechanism=MECHANISM_TEXT['confirmed_common_mechanism'] if confirmed else cause,
        alternative_explanations=alts, suggested_intervention=p['recommendation']['action'],
        risks=list(p['recommendation']['tradeoffs']), intervention_risk=p['intervention_risk'], verification_plan=p['verification'],
        additive=False, note='impact is the primary finding\'s alone; related findings describe the same sessions and are not added')


def _finite(v, path='$'):
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError(f'non-finite number at {path}')
    if isinstance(v, dict):
        for k, x in v.items():
            _finite(x, f'{path}.{k}')
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _finite(x, f'{path}[{i}]')


def build(home, only=None, days=7, now=None, source='hermes', claude_dir=None, multipliers=None, rules=None, snap=None):
    s = snap or Snapshot(home, only, days, now, source, claude_dir, multipliers)
    fs, errors = [], []
    for rule in rules or RULES:
        try:
            fs += rule(s)
        except Exception as e:  # noqa: BLE001 - one broken rule must not hide the others; it is reported
            errors.append(dict(rule=rule.__name__.split('_')[0].upper(), error=type(e).__name__))
    _mark_overlaps(fs)
    fs.sort(key=rank_key)
    groups = _group(fs)
    fs.sort(key=rank_key)  # again with overlap demotion: findings that only support another's problem rank after it
    groups = [_summarise(g) for g in groups]
    for i, g in enumerate(groups, 1):
        g['priority'] = i
    for i, f in enumerate(fs, 1):
        f['priority'] = i
        for k in ('_sessions', '_mech', '_demoted'):
            f.pop(k, None)
    actionable = [f for f in fs if f['status'] in ('verified', 'investigate', 'experiment')]
    doc = dict(schema=SCHEMA, label=LABEL, generated_at=_iso(s.now), window_days=s.days, source=s.source,
               profiles=sorted({clean(r['profile']) for r in s.rows}),
               observed=dict(calls=len(s.rows), input_tokens=s.input_total, output_tokens=sum(r['output_tokens'] for r in s.rows if usage_known(r)),
                             cache_read_share_of_input=_share(sum(r['cached_input_tokens'] or 0 for r in s.rows if usage_known(r)), s.input_total),
                             weighted_units=round(s.weighted_total)),
               coverage=coverage(s), capabilities=capabilities(s), findings=fs, groups=groups,
               conclusion=('no_data' if not s.rows else 'recommendations' if actionable else
                           'observations_only' if fs else 'no_supported_recommendation'),
               rule_errors=errors,
               notes=['impacts are not additive: findings can describe the same calls (see overlaps_with and groups)',
                      'weighted units are a proxy, not billing; subscription limits are not visible',
                      'nothing is changed or run automatically'])
    _finite(doc)
    return doc


def explain(doc, fid):
    """The finding whose id is `fid`, or whose rule is `fid` when that rule produced exactly one finding."""
    hits = [g for g in doc.get('groups', []) if g['id'] == fid] or [f for f in doc['findings'] if f['id'] == fid] or [f for f in doc['findings'] if f['rule'] == fid.upper()]
    return hits[0] if len(hits) == 1 else None


# ---- text rendering ------------------------------------------------------------------------------------------------

def _n(v):
    if v is None:
        return 'unknown'
    if isinstance(v, float) and not v.is_integer():
        return f'{v:,.2f}'
    v = int(v)
    for at, div, suf in ((1e9, 1e9, 'B'), (1e6, 1e6, 'M'), (1e4, 1e3, 'K')):
        if abs(v) >= at:
            return f'{v / div:.1f}{suf}'
    return f'{v:,}'


def _pct(v):
    return 'unknown' if v is None else f'{100 * v:.1f}%'


_LEVEL_TEXT = {'experimentally_verified': 'experimentally verified', 'observed': 'observed', 'inferred': 'inferred (cause not verified)',
               'simulated': 'simulated (not measured)', 'insufficient_evidence': 'insufficient evidence'}
_TIER_TEXT = {'verified': 'VERIFIED', 'investigate': 'INVESTIGATE', 'experiment': 'EXPERIMENT FIRST',
              'observation': 'OBSERVATION', 'collect_evidence': 'COLLECT EVIDENCE'}
_QUAL = {'upper_bound': 'up to', 'estimate': 'est.', 'simulated': 'simulated', 'observed': '', 'experimental': ''}


def _impact_line(f):
    i = f['impact']
    if i['value'] is None:
        return None
    share = i.get('share_of_window_input', i.get('share_of_window_weighted'))
    q = _QUAL.get(i['qualifier'], i['qualifier'])
    return (f"{i['metric'].replace('_', ' ')}: {(q + ' ') if q else ''}{_n(i['value'])}"
            + (f' ({_pct(share)} of window)' if share is not None else ''))


def render_finding(f, full=False):
    lines = [f"PRIORITY {f['priority']}  [{_TIER_TEXT[f['status']]}]  {f['id']}", f"  {clean(f['title'], 120)}"]
    sc = ', '.join(f"{k} {clean(', '.join(v) if isinstance(v, list) else v)}" for k, v in f['scope'].items() if k != 'source')
    if sc:
        lines.append(f'  Scope: {sc}')
    imp = _impact_line(f)
    if imp:
        lines.append(f'  {imp}')
    lines += [f"  Evidence: {_LEVEL_TEXT[f['evidence_level']]}", f"  Action: {f['recommendation']['action']}"]
    if f['recommendation']['tradeoffs']:
        lines.append(f"  Risk: {f['recommendation']['tradeoffs'][0]}")
    if f['overlaps_with']:
        n = len(f['overlaps_with'])
        lines.append(f"  Overlaps: {', '.join(f['overlaps_with'])} (same sessions; do not add)" if full or n <= 2 else
                     f"  Overlaps {n} other findings (same sessions; do not add)")
    lines.append(f"  Inspect: {f['inspect'][0]}")
    if full:
        lines += ['', '  Observation:'] + [f'    {k}: {clean(json.dumps(v), 200)}' for k, v in f['observation'].items()]
        lines += ['  Why: ' + f['recommendation']['reason'], '  Verify: ' + f['verification'].get('method', '').replace('_', ' ')]
        for k in ('baseline', 'treatment', 'success_metric', 'quality_requirement'):
            if k in f['verification']:
                lines.append(f"    {k.replace('_', ' ')}: {f['verification'][k]}")
        lines += [f'    run: {c}' for c in f['verification'].get('commands', [])]
        lines += ['  Limitations:'] + [f'    - {x}' for x in f['limitations']]
        lines += ['  Basis: ' + f['impact']['basis']]
    return lines


_REL_TEXT = {'confirmed_common_mechanism': 'confirmed common mechanism', 'likely_associated': 'likely associated',
             'shared_observation': 'shares sessions only', 'independent': 'independent'}


def render_group(g, doc, full=False):
    by = {f['id']: f for f in doc['findings']}
    p = by[g['primary']]
    lines = [f"PROBLEM {g['priority']}  [{_TIER_TEXT[p['status']]}]  {g['id']}", f"  {clean(g['title'], 120)}"]
    sc = ', '.join(f"{k} {clean(', '.join(v))}" for k, v in g['scope'].items() if k != 'source')
    if sc:
        lines.append(f'  Scope: {sc}' + (f" ({g['sessions_affected']} session(s))" if g['sessions_affected'] else ''))
    imp = _impact_line(p)
    if imp:
        lines.append(f'  Observed: {imp}')
    lines += [f"  Why it matters: {g['why_it_matters']}", f"  Evidence: {_LEVEL_TEXT[g['evidence_level']]}",
              f"  Possible cause ({g['mechanism_status']}): {g['possible_mechanism']}",
              f"  Other explanations: {'; '.join(g['alternative_explanations'][:2])}", f"  Change: {g['suggested_intervention']}"]
    if g['risks']:
        lines.append(f"  Risk: {g['risks'][0]}")
    lines.append(f"  Verify: {g['verification_plan'].get('method', '').replace('_', ' ')}")
    for m in g['members']:
        lines.append(f"  Also: {m['id']} {clean(by[m['id']]['title'], 80)} ({_REL_TEXT[m['relation']]}; sizes not added)")
    lines.append(f"  Inspect: {p['inspect'][0]}")
    return lines


def render(doc, top=DEFAULT_TOP, show_all=False):
    c, o = doc['coverage'], doc['observed']
    srcs = ', '.join(doc['capabilities']) or 'no source'
    lines = ['TOKENSCOPE / OPTIMISE', f"Last {doc['window_days']:g} days · {srcs} · {len(doc['profiles'])} profile(s)", '']
    if doc['conclusion'] == 'no_data':
        return '\n'.join(lines + ['No calls recorded in this window. Make a few agent calls with the plugin enabled, or pass --days / --home.'])
    lines += ['Observed usage', f"  {_n(o['input_tokens'])} input tokens, {_n(o['output_tokens'])} output tokens",
              f"  {_pct(o['cache_read_share_of_input'])} of input was cache reads", f"  {o['calls']:,} recorded calls", '',
              'Coverage', f"  {c['covered_days']:g} of {c['requested_days']:g} requested days observed"
              + (' (retention-limited)' if c['retention_limited'] else ''),
              f"  {c['unknown_usage_calls']:,} calls with unknown usage",
              f"  Verified outcomes: {c['outcomes']['joined']} joined task(s)" if c['outcomes']['joined'] else '  Verified outcomes: none recorded']
    if c['gaps_over_12h']:
        lines.append(f"  {c['gaps_over_12h']} gap(s) over 12h with no calls (longest {c['longest_gap_hours']}h)")
    fs = doc['findings']
    gs = doc.get('groups') or []
    # default: problems (grouped findings); --all: every individual finding; --explain <id> reaches either
    items, noun = (fs, 'finding') if show_all or not gs else (gs, 'problem')
    shown = items if show_all else items[:top]
    for x in shown:
        lines += [''] + (render_finding(x) if noun == 'finding' else render_group(x, doc))
    lines.append('')
    if doc['conclusion'] == 'no_supported_recommendation':
        lines.append('No sufficiently supported optimisation recommendation is available for this window.')
    elif doc['conclusion'] == 'observations_only':
        lines.append('No change is recommended yet: the findings above are observations or evidence to collect.')
    if len(items) > len(shown):
        lines.append(f'{len(items) - len(shown)} more {noun}(s): --all, or --explain <id>.')
    elif noun == 'problem' and len(fs) > len(gs):
        lines.append(f'{len(fs)} findings in {len(gs)} problem(s): --all lists every finding.')
    if doc['rule_errors']:
        lines.append('Rules that failed: ' + ', '.join(f"{e['rule']} ({e['error']})" for e in doc['rule_errors']))
    lines += ['NEXT STEP', '  tokenscope optimise --explain <id> for evidence, risks and how to verify.',
              'Impacts overlap and are not additive. Weighted units are proxies, not billing. Nothing was changed.']
    return '\n'.join(lines)


def run(args):
    # names from logs can hold characters a legacy console code page (e.g. cp1252) cannot encode: replace, never crash
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    home = sources.hermes_home(args.home)
    if args.source == 'claude-code' and args.profile and profile.CLAUDE_AGENT not in args.profile:
        print(f'tokenscope optimise: --source claude-code reports {profile.CLAUDE_AGENT} only; drop --profile or use --source all.')
        return 2
    doc = build(home, args.profile, args.days, source=args.source, claude_dir=args.claude_dir, multipliers=args.multipliers)
    if args.explain:
        f = explain(doc, args.explain)
        if f is None:
            ids = ', '.join(x['id'] for x in doc.get('groups', []) + doc['findings']) or 'none'
            print(f'tokenscope optimise: no single finding {clean(args.explain)!r} in this window (ids: {ids})')
            return 2
        print(json.dumps(f, indent=2, allow_nan=False) if args.json else
              '\n'.join(render_group(f, doc) if f['id'].startswith('G-') else render_finding(f, full=True)))
        return 0
    if args.json:
        print(json.dumps(doc, indent=2, allow_nan=False))
    else:
        print(render(doc, args.top, args.all))
    return 0
