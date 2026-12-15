"""`tokenscope optimise`: evidence-based recommendations over the existing read-only analyses (docs/recommendations.md).

One bounded snapshot is read once (ledger rows, session metadata, tool results, failed calls, outcomes, compression
experiments); each rule is a pure function of that snapshot and returns structured findings. Nothing here parses
rendered output, writes a file, calls a network or a model, or runs a command: suggested commands are fixed strings.

Rules never sum findings into a savings total: impacts are reported per finding with `additive: false`, findings that
share sessions are cross-referenced in `overlaps_with`, and estimates (chars/4, upper bounds) are labelled as such.
A model change is never recommended from usage share alone; without verified outcomes the rule asks for evidence.
"""

import bisect
import copy
import hashlib
import json
import math
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import anomalies, attrib, breakdown, hermesconfig, latency, modelcaps, outcomes, profile, sources, summary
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
# R02/R15: tools whose results can change a file or run arbitrary commands (a re-read after one is a legitimate re-read).
# Edit targets are not recorded in tool results, so any such call between two reads counts, whichever file it touched.
WRITE_TOOLS = frozenset({'write_file', 'patch', 'edit_file', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch'})
READONLY_FAMILIES = frozenset({'cat', 'ls', 'dir', 'type', 'head', 'tail', 'wc', 'rg', 'grep', 'find', 'pwd', 'which', 'where',
                               'get-content', 'get-childitem', 'select-string', 'cce', 'diff', 'echo'})
DISCOVERY_TOOLS = frozenset({'search_files', 'Grep', 'Glob', 'grep', 'glob'})
DISCOVERY_MIN_TOKENS = 1_000  # a 'broad' discovery result: >= 1K est. tokens
WEB_TOOLS = frozenset({'web_extract', 'web_search', 'WebFetch', 'WebSearch'})
R15_MIN = 3               # candidate needs >= 3 occurrences (web: 5)
R15_WEB_MIN, R15_WEB_BIG = 5, 8_000
LAT_MIN_N = 30            # R13: calls per comparable group (source, model, prompt size, cache state)
LAT_PRE_SHARE = 0.5       # R13: p50 time to first chunk / p50 total duration at or above this = the call mostly waits
R14_MIN_CALLS = 30        # R14: calls per project (target and each comparable)
R14_MIN_ATTRIBUTED = 0.8  # R14: share of the window's calls whose project is explicit or inferred
R14_MIN_COMPARABLE = 2
R14_RATIO = 2.0
R14_MIN_WRITE_RATE, R14_MIN_WRITE_TOKENS = 0.05, 50_000
R14_MIN_RESULTS, R14_MIN_MEAN_TOKENS = 10, 1_000
BASELINE_MIN_DAYS = 3     # usage_context: active days needed before 'change vs your own baseline' is stated
QUOTA_NOTE = ('Subscription plan, quota and remaining capacity are not visible to TokenScope: every share here is a share of your own '
              'observed usage, and weighted units are a proxy, not billing.')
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
        self.latency_rows = sources.load_latency_rows(self.home, self.only, self.since)  # one read: failed calls and R13 timing
        self.failed = [r for r in self.latency_rows if r['outcome'] != 'success']
        self.start = sources.ledger_start(self.home, self.only)
        self.limits = summary.limits(self.home)
        self.caps = modelcaps.load(self.home)
        self.hcfg = hermesconfig.Reader(self.home)  # allowlisted Hermes settings, read lazily and only when a finding needs one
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
           source='hermes', mult=None, route_limits=None, limits=None, base_rows=(), caps=None, latency_rows=None, hcfg=None):
        """A snapshot from in-memory data (tests, future adapters): same derived fields as a ledger read."""
        s = cls.__new__(cls)
        s.home, s.days, s.source, s.only = Path('.'), _bound_days(days), source, None
        days = s.days
        s.now = now or time.time()
        s.since = s.now - days * 86400
        s.rows = [r for r in rows if r['started_at'] >= s.since]
        s.all_rows = list(base_rows) + list(rows)
        s.meta, s.results, s.failed = meta or {}, list(results), list(failed)
        s.latency_rows = list(latency_rows) if latency_rows is not None else [r for r in s.rows if r['kind'] == 'main'] + s.failed
        s.hermes_results = len(s.results)
        s.start = start if start is not None else min((r['started_at'] for r in s.all_rows), default=None)
        s.limits = limits or dict(cap=summary.CAP, soon=summary.SOON, now=summary.NOW)
        s.mult, s.route_limits = mult or {}, route_limits or {}
        s.caps = caps or dict(explicit={}, recorded={})
        s.hcfg = hcfg or hermesconfig.Reader(None)  # tests pass hermesconfig.Reader(<dir>)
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
        # tool results the rules can trust: a malformed row is counted, never guessed at
        self.rs = [r for r in self.results if _valid_result(r)]
        self.bad_results = len(self.results) - len(self.rs)
        self._calls_ix = None
        self._proj = {}

    def calls_index(self):
        """{session: ([started_at], [main call])}: built once, shared by every rule that joins results to calls."""
        if self._calls_ix is None:
            self._calls_ix = {}
            for sid, rs in self.by_session.items():
                calls = _main_calls(rs)
                self._calls_ix[sid] = ([r['started_at'] for r in calls], calls)
        return self._calls_ix

    def project_of(self, sid):
        """(label, attribution) of a session. explicit: state.db recorded a git repo root; inferred: only a working
        directory (its base name); unavailable: no state.db session, or the home folder. Labels are base names, never paths."""
        if sid not in self._proj:
            m = self.meta.get(sid) if sid else None
            key = attrib.project_key(m, Path.home())
            self._proj[sid] = (key, 'unavailable' if m is None or key == attrib.NO_PROJECT else 'explicit' if m['root'] else 'inferred')
        return self._proj[sid]

    def for_project(self, name):
        """A view holding only the sessions attributed (explicit or inferred) to project `name`: no reload."""
        want = name.lower()

        def mine(sid):
            label, attr = self.project_of(sid)
            return attr != 'unavailable' and label.lower() == want
        v = copy.copy(self)
        v.rows = [r for r in self.rows if mine(r['session_id'])]
        v.all_rows = [r for r in self.all_rows if mine(r['session_id'])]
        v.results = [r for r in self.results if mine(r.get('session'))]
        v.failed = [r for r in self.failed if mine(r.get('session_id'))]
        v.latency_rows = [r for r in self.latency_rows if mine(r.get('session_id'))]
        v._derive()
        return v


def _valid_result(r):
    return (isinstance(r, dict) and isinstance(r.get('tool'), str) and type(r.get('chars')) is int and r['chars'] >= 0
            and type(r.get('later_calls')) is int and r['later_calls'] >= 0 and isinstance(r.get('session'), str))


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
                      'tool time: no source records when a tool started or finished',
                      'latency beyond R13 (per-model percentiles): run `tokenscope latency`'])


def capabilities(s):
    """Per source present in the window: what this run could actually read. Data-driven: 'unavailable' means none
    was found here, not that the source can never provide it."""
    out = {}
    lat = latency_availability(s)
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
                         provider_billing='not established',
                         **lat.get(kind, dict(request_timing='unavailable', pre_generation_delay='unavailable',
                                              decode_throughput='unavailable', total_duration='unavailable', tool_time='unavailable')))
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
    'R13': ('Not identified: time to first chunk mixes network, provider queueing and prefill, which the client cannot separate.',
            ['Provider load at that time of day', 'Larger prompts need longer prefill', 'A cold cache'], 'low'),
    'R14': ('Not identified: the project differs from comparable projects, but the ledger cannot say whether the work or the setup differs.',
            ['The project has harder tasks', 'Different tool configuration or toolset', 'Too few comparable projects'], 'medium'),
    'R15': ('Candidate only: a tool pattern repeats or returns oversized results, but whether that was necessary is unknown.',
            ['The repetition was needed for the task', 'Search arguments are not recorded, so the same size does not prove the same query'], 'low'),
}
UNIDENTIFIED = frozenset(('R04:unexplained', 'R06', 'R07', 'R08', 'R13', 'R14', 'R15'))
RISKS = ('low', 'medium', 'high')


def _mkey(rule, scope):
    return f"{rule}:{scope['association']}" if rule == 'R04' and scope.get('association') else rule


def finding(rule, key, *, category, title, status, level, scope, observation, impact, action, reason, tradeoffs,
            verification, limitations, inspect, sessions=(), mech=(), configuration=()):
    assert status in TIERS and level in LEVELS
    cause, alts, risk = META[_mkey(rule, scope)]
    kind = KIND_OF[status]
    f = dict(id=_fid(rule, key), rule=rule, category=category, title=title, status=status, kind=kind, evidence_level=level,
             scope=scope, observation=observation, impact=dict(impact, additive=False),
             recommendation=dict(action=action, reason=reason, tradeoffs=list(tradeoffs)),
             possible_cause=cause, alternative_explanations=list(alts),
             intervention_risk='low' if kind in ('observation', 'evidence_collection') else risk,
             verification=verification, limitations=list(limitations), inspect=list(inspect),
             overlaps_with=[], _sessions=sorted(set(sessions)), _mech=sorted(set(mech)))
    if configuration:
        f['configuration'] = list(configuration)
    return f


def _profiles_of(s, sids):
    return sorted({r['profile'] for sid in sids for r in s.by_session.get(sid, ())})


def _setting(s, profiles, key, change, consequences, verify, lever=lambda v: True):
    """A configuration block for an allowlisted Hermes setting, or None when it cannot help: no Hermes profile is
    affected, or every affected profile's value was read and `lever(value)` says it is not what the finding describes."""
    obs = [o for o in (s.hcfg.observe(p, key) for p in sorted(set(profiles))) if o.get('reason') != 'not_hermes']
    todo = [o['profile'] for o in obs if o['state'] not in ('set', 'default') or lever(o['value'])]  # profiles where it is the lever
    return hermesconfig.advise(s.hcfg, todo, key, change, consequences, verify) if todo else None


def _settings(*blocks):
    return [b for b in blocks if b]


def pressure(s, sids):
    """What the calls of these sessions are made of, as shares of THEIR OWN tokens (known usage only; a route that does not
    report a cache field leaves that share unknown, never zero). A resource profile for people without a per-token bill."""
    rows = [r for sid in sids for r in s.by_session.get(sid, ()) if usage_known(r)]
    if not rows:
        return None
    inp, out = sum(r['input_tokens'] for r in rows), sum(r['output_tokens'] for r in rows)
    c = [r for r in rows if r['cached_input_tokens'] is not None]
    cin, read = sum(r['input_tokens'] for r in c), sum(r['cached_input_tokens'] for r in c)
    cw = [r for r in c if r['cache_write_tokens'] is not None]
    sw = {sid: sum(s.w[id(r)] or 0 for r in s.by_session[sid]) for sid in set(sids) if sid in s.by_session}
    return dict(basis='the sessions this finding describes; shares of their own tokens, not of any account limit',
                sessions=len(sw), calls=len(rows), input_tokens=inp, output_tokens=out,
                cache_read_share_of_input=_share(read, cin), uncached_input_share_of_input=_share(cin - read, cin),
                cache_write_share_of_input=_share(sum(r['cache_write_tokens'] for r in cw), sum(r['input_tokens'] for r in cw)),
                output_share_of_tokens=_share(out, inp + out),
                top_session_share_of_weighted=_share(max(sw.values(), default=0), sum(sw.values())) if len(sw) > 1 else None)


def usage_context(s):
    """Subscription-friendly context for the whole window: weighted units per active day against the user's own earlier days,
    concentration and resource per verified success. Never a money, quota or account-limit figure."""
    day = lambda r: int(r['started_at'] // 86400)
    cur = [(r, s.w[id(r)]) for r in s.rows if s.w[id(r)] is not None]
    cur_days = {day(r) for r, _ in cur}
    lo = s.since - anomalies.BASELINE_DAYS * 86400
    base = [(r, attrib.weighted_or_none(r, DEFAULT_WEIGHTS, s.mult, s.meta)) for r in s.all_rows if lo <= r['started_at'] < s.since]
    base = [(r, w) for r, w in base if w is not None]
    base_days = {day(r) for r, _ in base}
    per_day = sum(w for _, w in cur) / len(cur_days) if cur_days else None
    base_per_day = sum(w for _, w in base) / len(base_days) if len(base_days) >= BASELINE_MIN_DAYS else None
    sw = {sid: sum(s.w[id(r)] or 0 for r in rs) for sid, rs in s.by_session.items()}
    proj = defaultdict(float)
    for sid, w in sw.items():
        label, attr = s.project_of(sid)
        if attr != 'unavailable':
            proj[label] += w
    top = max(sorted(proj.items()), key=lambda kv: kv[1], default=None)
    passed = sum(t['passed'] for t in s.joined)
    return dict(
        weighted_units=round(s.weighted_total), active_days=len(cur_days),
        weighted_per_active_day=None if per_day is None else round(per_day),
        baseline=dict(active_days=len(base_days), weighted_per_active_day=None if base_per_day is None else round(base_per_day),
                      change_ratio=None if not base_per_day or per_day is None else round(per_day / base_per_day - 1, 3),
                      basis=f'your own active days in the {anomalies.BASELINE_DAYS} days before this window (same profiles); needs {BASELINE_MIN_DAYS}+ active days'),
        concentration=dict(sessions=len(sw), top_session_share_of_weighted=_share(max(sw.values(), default=0), s.weighted_total) if len(sw) > 1 else None,
                           top_project=clean(top[0]) if top else None, top_project_share_of_weighted=_share(top[1], s.weighted_total) if top else None,
                           attributed_share_of_weighted=_share(sum(proj.values()), s.weighted_total)),
        verified=dict(joined_tasks=len(s.joined), min_tasks=MIN_TASKS,
                      weighted_per_verified_success=round(sum(t['cost'] for t in s.joined) / passed, 1) if len(s.joined) >= MIN_TASKS and passed else None),
        subscription_quota='not_observable', note=QUOTA_NOTE)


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

def exposure_split(s, rs):
    """Apportion chars/4 x later_calls exposure of results `rs` over the cache state of the ledger calls that followed
    each result: cache-read, cache-write (written to the cache on that call) and uncached (fresh) tokens. The result is
    assumed spread evenly through each later prompt (an apportionment, not a measurement). Exposure that cannot be joined
    to recorded per-call cache fields (no ledger session such as a Claude Code subagent, fewer ledger calls than
    transcript turns, cache fields not reported) is `unattributed`, never guessed."""
    ix = s.calls_index()
    read = write = fresh = unatt = 0.0
    for r in rs:
        n, later = r['chars'] // 4, r['later_calls']
        if not later or not n:
            continue
        starts, calls = ix.get(r['session'], ([], []))
        ts = r.get('ts')
        taken = [] if not isinstance(ts, (int, float)) else calls[bisect.bisect_right(starts, ts):][:later]
        unatt += n * (later - len(taken))
        for c in taken:
            inp, cr, cw = c['input_tokens'], c['cached_input_tokens'], c['cache_write_tokens']
            if not inp or cr is None or cw is None:
                unatt += n
                continue
            fr = min(cr, inp) / inp
            fw = min(cw, inp - min(cr, inp)) / inp
            read, write, fresh = read + n * fr, write + n * fw, fresh + n * (1 - fr - fw)
    return dict(cache_read_tokens=round(read), cache_write_tokens=round(write), uncached_tokens=round(fresh),
                unattributed_tokens=round(unatt),
                basis='each later call\'s recorded cache read / write / uncached shares of its prompt, applied to the result\'s '
                      'chars/4; assumes the result is spread evenly through the prompt')


def r01_tool_output(s):
    if not s.rs:
        return []
    by = defaultdict(list)
    for r in s.rs:
        by[attrib.tool_group(r['tool'])].append(r)
    all_reread = sum(r['chars'] // 4 * r['later_calls'] for r in s.rs)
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
                             unreferenced_large_results_heuristic=len(unref), window_days=s.days,
                             exposure_split=exposure_split(s, focus),
                             compaction=dict(results_followed_by_boundary=sum(bool(r['bounded']) for r in focus),
                                             results_without_boundary=sum(not r['bounded'] for r in focus),
                                             note='exposure stops at the first compaction boundary after a result; where none was '
                                                  'seen the exposure runs to the end of the session and is an upper bound'),
                             attribution_impossible=['which later calls actually used the result (not recorded)',
                                                     'whether a later call re-fetched the same information instead',
                                                     'exact result tokens (chars/4 estimate)'],
                             malformed_results_skipped=s.bad_results),
            impact=dict(metric='estimated_context_exposure_tokens', value=exposure,
                        qualifier='upper_bound' if upper else 'estimate', share_of_window_input=share,
                        basis='upper-bound context exposure: result chars/4 x later assistant turns, not provider token '
                              'accounting and not savings; most of it is cache reads, which weighted units already discount'),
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


def _modifiers(results):
    """{session: (sorted write-tool ts, sorted command-running ts)} for R02/R15: what could change a file between two results."""
    out = defaultdict(lambda: ([], []))
    for r in results:
        ts = r.get('ts')
        if not isinstance(ts, (int, float)):
            continue
        if r['tool'] in WRITE_TOOLS:
            out[r['session']][0].append(ts)
        elif r['tool'] in attrib.SHELL_TOOLS and r.get('family') not in READONLY_FAMILIES:
            out[r['session']][1].append(ts)
    for w, c in out.values():
        w.sort()
        c.sort()
    return out


def _between(mods, sid, t0, t1):
    """(write/edit tool ran, command ran) strictly after t0 and up to t1 in session sid."""
    if sid not in mods:
        return False, False
    return tuple(bisect.bisect_right(ts, t1) > bisect.bisect_right(ts, t0) for ts in mods[sid])


def _is_discovery(r):
    return r['tool'] in DISCOVERY_TOOLS or (r['tool'] in attrib.SHELL_TOOLS and r.get('family') in ('rg', 'grep', 'find'))


def _discovery_repeats(s, mods):
    """Consecutive broad discovery results (search/glob/rg/find) of one tool in one session with identical size, no
    compaction boundary and no write/edit tool between. Search arguments are not recorded: 'same size' never proves 'same query'."""
    groups = defaultdict(list)
    for r in s.rs:
        if _is_discovery(r) and r['chars'] // 4 >= DISCOVERY_MIN_TOKENS and isinstance(r.get('ts'), (int, float)):
            groups[(r['session'], r['tool'])].append(r)
    reps, sess = [], set()
    for (sid, _), rs in groups.items():
        rs.sort(key=lambda r: r['ts'])
        for a, b in zip(rs, rs[1:]):
            if not a['bounded'] and a['chars'] == b['chars'] and not _between(mods, sid, a['ts'], b['ts'])[0]:
                reps.append(b)
                sess.add(sid)
    return dict(repeats=len(reps), results=reps, sessions=sess)


def r02_repeated_reads(s):
    groups = defaultdict(list)
    for r in s.rs:
        if r['tool'] in attrib.READ_TOOLS and r['path']:
            groups[(r['session'], r['path'])].append(r)
    mods = _modifiers(s.rs)
    same, clean_same, shell_same, diff, across, after_write, unordered = [], [], [], 0, 0, 0, 0
    files, sess = set(), set()
    for (sid, path), rs in groups.items():
        rs.sort(key=lambda r: r['ts'] if isinstance(r.get('ts'), (int, float)) else 0)
        for a, b in zip(rs, rs[1:]):
            if not all(isinstance(x.get('ts'), (int, float)) for x in (a, b)):
                unordered += 1  # order between the reads is unknown: nothing can be said about what happened between
                continue
            w, sh = _between(mods, sid, a['ts'], b['ts'])
            if a['bounded']:  # a compaction boundary follows the earlier read, maybe before this one: a legitimate re-read
                across += 1
            elif w:  # a write/edit tool ran in this session between the reads (target not recorded): a legitimate re-read
                after_write += 1
            elif a['chars'] != b['chars']:  # a different slice, or the file changed: indistinguishable here
                diff += 1
            else:
                same.append(b)
                (shell_same if sh else clean_same).append(b)
                files.add((sid, path))
                sess.add(sid)
    disc = _discovery_repeats(s, mods)
    if len(same) < R02_MIN_REPEATS:
        return []
    extra = sum(r['chars'] // 4 for r in same)
    exposure = sum(r['chars'] // 4 * r['later_calls'] for r in same)
    share = _share(exposure, s.input_total)
    worst = max(sorted(files), key=lambda k: len(groups[k]))  # sorted first: ties resolve the same way every run
    # Exact verification is never possible (content is not stored). The strongest case: enough identical-size repeats with
    # no command-running tool between them. If most could follow a shell command that may have changed the file, the
    # evidence is downgraded to 'insufficient_evidence' and the finding is only an observation.
    firm = len(clean_same) >= R02_MIN_REPEATS
    return [finding(
        'R02', 'reads', category='repeated_reads', title='The same file is read again with identical size in one session',
        status=_tier_by_share(share) if firm else 'observation', level='inferred' if firm else 'insufficient_evidence',
        scope=dict(source=s.source, tool='read_file'),
        observation=dict(identical_size_repeats=len(same), identical_size_no_command_between=len(clean_same),
                         identical_size_after_shell_command=len(shell_same), files=len(files), sessions=len(sess),
                         different_size_repeats_excluded=diff, possibly_across_compaction_excluded=across,
                         after_write_or_edit_tool_excluded=after_write, order_unknown_excluded=unordered,
                         repeated_discovery_same_size=disc['repeats'],
                         extra_read_est_tokens=extra, estimated_reread_tokens=exposure,
                         worst_file=clean(re.split(r'[\\/]', worst[1] or '')[-1]),  # base name only, / or \ paths
                         worst_reads=len(groups[worst]), window_days=s.days, malformed_results_skipped=s.bad_results),
        impact=dict(metric='estimated_context_exposure_tokens', value=exposure, qualifier='upper_bound',
                    share_of_window_input=share, basis='upper-bound context exposure: repeat chars/4 x later turns; identical size is not proof the content was unchanged'),
        action='Re-use the earlier read, or read only the needed lines (offsets, grep, code search) when revisiting a file.',
        reason='Identical-size reads of one file in one session, with no compaction boundary or write/edit tool between, may repeat context already present',
        tradeoffs=['A re-read after an edit or for verification is legitimate; identical size cannot rule that out'],
        verification=experiment('before_after_with_outcomes', 'current read pattern', 'targeted reads / code search',
                                commands=['tokenscope profile', 'tokenscope outcome run --help']),
        limitations=['Potential inefficiency, not confirmed waste', 'A repeated path alone is never counted as waste',
                     'Read offsets/limits are not recorded; different slices of equal size look identical, and a changed file '
                     'of a different size looks like a different slice',
                     'Write/edit tools between two reads are detected by tool name only (their target file is not recorded); '
                     'edits made by a shell command are invisible and are only flagged when a command-running tool ran between the reads',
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
        mech=[h['_sid'] for h in hits if set(h['triggers']) - {'configured_threshold_only'}],
        configuration=_settings(_setting(
            s, profiles, 'compression.threshold_tokens',
            f"Trial: set an absolute compaction cap below the largest observed peak input ({max(h['peak_input'] for h in hits):,} tokens); "
            'Hermes compacts at the lower of this cap and the ratio threshold.',
            ['Compaction runs earlier and more often; each one rewrites the history (a cache write) and can lose detail',
             'The cap is yours to choose: no value is derived from this data'],
            'Change one profile only. Run the same tasks before and after, then compare weighted units, cache-write tokens and verified outcomes.',
            lever=lambda v: v is None or v > max(h['peak_input'] for h in hits))))]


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
            sessions=[sid for sid, _ in g], configuration=_r04_settings(s, kind, [sid for sid, _ in g])))
    return out


def _r04_settings(s, kind, sids):
    """Documented Hermes settings that rewrite sent history (and so break the cached prefix); only for compaction/pruning."""
    if kind != 'context_rewrite':
        return []
    ps, ver = _profiles_of(s, sids), 'Change one profile only. Run the same tasks before and after, then compare cache-write tokens, weighted units and verified outcomes.'
    return _settings(
        _setting(s, ps, 'compression.proactive_prune_tokens', 'Trial: set to 0 (off). Hermes documents that each committed prune rewrites sent history and breaks the prompt-cache prefix.',
                 ['Old tool output stays in context and is re-sent on every call until a compaction', 'Context grows faster, so compaction fires sooner'], ver,
                 lever=lambda v: bool(v)),
        _setting(s, ps, 'compression.micro_compact', 'Trial: set to false. Hermes documents that every micro-compaction pass rewrites sent history and breaks the cache prefix.',
                 ['The amortised compression stall returns as larger, less frequent compactions', 'Context carries more raw history'], ver,
                 lever=lambda v: v is True),
        _setting(s, ps, 'compression.threshold', 'Trial: raise to 0.8 so compaction fires later (Hermes floors windows below 512K at 0.75; only values above 0.75 override that floor).',
                 ['Contexts grow larger before compaction, so each call carries more input', 'A later compaction summarises more at once and can lose detail'], ver,
                 lever=lambda v: v < 0.8))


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
                    limitations=['Simulated, not measured', 'Selection bias: models were chosen for different tasks'],
                    configuration=_settings(_setting(
                        s, sorted({r['profile'] for r in s.rows if breakdown._model(r, s.meta) == model}), 'model.default',
                        f'For the experiment profile only: set the main model to {clean(best["target"])} for the trial run; do not change routing before the experiment passes.',
                        ['Quality on these tasks is unverified; a cheaper model can need more retries', 'A model switch rebuilds the prompt cache'],
                        'Run the same task suite on both models, interleaved, and compare weighted units per verified success.')), **common)]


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
        sessions=[sid for sid in s.by_session if (s.meta.get(sid) or {}).get('parent')],
        configuration=_settings(_setting(
            s, _profiles_of(s, [sid for sid in s.by_session if (s.meta.get(sid) or {}).get('parent')]), 'delegation.max_spawn_depth',
            'Trial: set to 1 (flat delegation: no orchestrator-to-leaf nesting). Hermes notes that each depth level multiplies cost.',
            ['Tasks that relied on nested orchestration must be done by one level of children or the parent', 'Quality and wall-clock time can change'],
            'Change one profile only. Run the same task types before and after; compare child sessions, weighted units and verified outcomes.',
            lever=lambda v: v > 1)))]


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


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _timed_calls(s):
    """One dict per successful main call with usable start time: source, model, prompt bucket, latency.classify status and
    the intervals. A malformed row (no numeric started_at) is skipped and counted, never fabricated."""
    failed_ids = {(r.get('session_id'), r['request_id']) for r in s.latency_rows
                  if isinstance(r, dict) and r.get('outcome') == 'failed' and r.get('request_id') is not None}
    out, bad = [], 0
    for r in s.latency_rows:
        if not isinstance(r, dict) or r.get('outcome') != 'success' or r.get('kind', 'main') != 'main':
            continue
        if not _num(r.get('started_at')):
            bad += 1
            continue
        st, ttfc, gen = latency.classify(r, r.get('request_id') is not None and (r.get('session_id'), r['request_id']) in failed_ids)
        end = r.get('ended_at')
        total = end - r['started_at'] if _num(end) and end >= r['started_at'] and st != 'retried' else None
        out.append(dict(source=_source_of(str(r.get('profile') or '')), model=breakdown._model(r, s.meta), bucket=latency._bucket(r),
                        status=st, ttfc=ttfc, gen=gen, total=total, out=r.get('output_tokens') if _num(r.get('output_tokens')) else None))
    return out, bad


def latency_availability(s, calls=None):
    """Per source, what timing data exists in this window: 'available' (every call), 'partial', 'unavailable' (none).
    Tool time is not recorded by any source. Nothing here is estimated: a level is a count of calls that have the data."""
    calls = calls if calls is not None else _timed_calls(s)[0]
    level = lambda n, d: 'unavailable' if not n else 'available' if n == d else 'partial'  # noqa: E731
    out = {}
    for src in sorted({c['source'] for c in calls}):
        cs = [c for c in calls if c['source'] == src]
        out[src] = dict(
            request_timing=level(sum(c['status'] in ('ok', 'retried') for c in cs), len(cs)),
            pre_generation_delay=level(sum(c['ttfc'] is not None for c in cs), len(cs)),
            decode_throughput=level(sum(c['status'] == 'ok' and c['gen'] is not None and c['gen'] >= latency.MIN_GEN_S and bool(c['out'])
                                        for c in cs), len(cs)),
            total_duration=level(sum(c['total'] is not None for c in cs), len(cs)),
            tool_time='unavailable')  # no source records when a tool started or finished
    return out


def r13_latency(s):
    """Where the time of comparable calls goes. Comparable = same source, model, prompt-size bucket and cache state; a
    group needs LAT_MIN_N calls with timing. It states what was measured; it never says another model or provider would be
    faster, and it abstains when timing is missing (e.g. Claude Code transcripts, which record no request start/end)."""
    calls, bad = _timed_calls(s)
    groups = defaultdict(list)
    for c in calls:
        if c['status'] == 'ok':
            groups[(c['source'], c['model'], *c['bucket'])].append(c)
    hits = []
    for key, cs in sorted(groups.items()):
        pre = sorted(c['ttfc'] for c in cs)
        tot = sorted(c['total'] for c in cs if c['total'] is not None)
        if len(pre) < LAT_MIN_N or len(tot) < LAT_MIN_N:
            continue
        p_pre, p_tot = latency._pct(pre, 0.5), latency._pct(tot, 0.5)
        if not p_tot or p_pre / p_tot < LAT_PRE_SHARE:
            continue
        dec = sorted(c['out'] / c['gen'] for c in cs if c['gen'] is not None and c['gen'] >= latency.MIN_GEN_S and c['out'])
        prox = sorted(c['out'] / c['total'] for c in cs if c['total'] and c['out'])
        decode = len(dec) >= LAT_MIN_N
        rate = dec if decode else prox
        hits.append(dict(source=key[0], model=clean(key[1]), prompt_size=key[2], cache=key[3], calls=len(cs),
                         pre_generation_delay_p50_s=p_pre, pre_generation_delay_p95_s=latency._pct(pre, 0.95),
                         total_duration_p50_s=p_tot, pre_generation_share_of_total=round(p_pre / p_tot, 3),
                         output_tokens_per_s=dict(
                             basis='decode_interval' if decode else 'broader_total_duration_proxy', p50=latency._pct(rate, 0.5),
                             n=len(rate), note=None if decode else 'output tokens / total call duration: includes the wait before '
                                                                   'the first chunk, so it understates the decode rate'),
                         tool_time_s=None))
    if not hits:
        return []
    hits.sort(key=lambda h: (-h['calls'], h['source'], h['model'], h['prompt_size'], h['cache']))
    top = hits[0]
    return [finding(
        'R13', 'latency', category='latency', title='Calls in comparable groups spend most of their time before the first chunk',
        status='observation', level='observed', scope=dict(source=s.source, models=sorted({h['model'] for h in hits})[:5]),
        observation=dict(groups=hits[:5], groups_total=len(hits), min_calls_per_group=LAT_MIN_N, pre_generation_share_threshold=LAT_PRE_SHARE,
                         availability=latency_availability(s, calls), tool_time='unavailable: no source records tool start/end',
                         malformed_rows_skipped=bad, window_days=s.days),
        impact=dict(metric='pre_generation_delay_p50_s', value=top['pre_generation_delay_p50_s'], qualifier='observed',
                    share_of_window_input=None, basis='median client-side time to first chunk of the largest comparable group; '
                                                      'network + provider queueing + prefill, not separable here'),
        action='Compare the same prompts at a smaller size or with a warm cache before drawing any conclusion about the model or route.',
        reason='In these groups the median call waited for the first chunk for at least half of its total duration',
        tradeoffs=['Smaller prompts can drop context the task needed'],
        verification=experiment('before_after_with_outcomes', 'current prompt size / cache state', 'smaller prompt or warmer cache',
                                metric='time to first chunk on the same prompts', commands=['tokenscope latency'],
                                confounders=['provider load varies with time of day', 'network path', 'prompt contents']),
        limitations=['Time to first chunk is network + provider queueing + prefill, measured on the client; the parts are not separable',
                     'No claim is made about any other model or provider: only this model\'s own calls are compared, by prompt size and cache state',
                     'Tool time is not recorded by any source; total duration is the model call only',
                     'Claude Code transcripts have no request start/end timing and are never included'],
        inspect=['tokenscope latency'])]


def r15_tool_candidates(s):
    """Candidate tool/MCP findings, each only from what is recorded: repeated broad search results of identical size,
    an expensive result followed by a compaction boundary, oversized web retrieval. All are associations (level
    'inferred'), never 'investigate': search arguments, result use and the cause of compaction are not recorded."""
    out = []
    mods = _modifiers(s.rs)
    d = _discovery_repeats(s, mods)
    if d['repeats'] >= R02_MIN_REPEATS:
        rs = d['results']
        exposure = sum(r['chars'] // 4 * r['later_calls'] for r in rs)
        out.append(_candidate(
            s, 'discovery', 'Candidate: broad search results repeat with identical size', rs, exposure,
            dict(identical_size_repeats=d['repeats'], sessions=len(d['sessions']), extra_result_est_tokens=sum(r['chars'] // 4 for r in rs)),
            'Check whether these searches repeat the same query; if so, reuse the earlier result or narrow the pattern.',
            ['Identical size does not prove an identical query (arguments are not recorded) or an unchanged repository',
             'Only unmodified spans (no write/edit tool between) are counted']))
    by = defaultdict(list)
    for r in s.rs:
        if r['bounded'] and r['chars'] // 4 >= BIG_RESULT:
            by[attrib.tool_group(r['tool'])].append(r)
    for tool, rs in sorted(by.items()):
        if len(rs) >= R15_MIN:
            out.append(_candidate(
                s, ('compaction', tool), f'Candidate: large {clean(tool)} results were followed by a compaction boundary', rs,
                sum(r['chars'] // 4 * r['later_calls'] for r in rs),
                dict(tool=clean(tool), results=len(rs), largest_result_est_tokens=max(r['chars'] // 4 for r in rs)),
                'Look at whether narrower results from this tool would delay compaction; compare on the same tasks.',
                ['A compaction boundary after a result is an association: the cause of compaction is not recorded',
                 'Exposure here stops at the boundary, so it is an estimate, not an upper bound']))
    web = defaultdict(list)
    for r in s.rs:
        g = attrib.tool_group(r['tool'])
        if (r['tool'] in WEB_TOOLS or (g.startswith('mcp:') and re.search(r'fetch|web|browser|search', g))) and r['chars'] // 4 >= R15_WEB_BIG:
            web[g].append(r)
    for tool, rs in sorted(web.items()):
        if len(rs) >= R15_WEB_MIN:
            out.append(_candidate(
                s, ('web', tool), f'Candidate: oversized retrieval results from {clean(tool)}', rs,
                sum(r['chars'] // 4 * r['later_calls'] for r in rs),
                dict(tool=clean(tool), results_over_threshold=len(rs), threshold_est_tokens=R15_WEB_BIG,
                     mean_result_est_tokens=round(sum(r['chars'] // 4 for r in rs) / len(rs))),
                'Prefer extraction limits or targeted queries for this retrieval tool where its settings allow.',
                ['A large page can be what the task needed; size alone does not show waste']))
    return out


def _candidate(s, key, title, rs, exposure, obs, action, lims):
    share = _share(exposure, s.input_total)
    bounded_all = all(r['bounded'] for r in rs)
    return finding(
        'R15', key, category='tool_candidates', title=title, status='observation', level='inferred',
        scope=dict(source=s.source, candidate=True), observation=dict(obs, window_days=s.days, estimated_reread_tokens=exposure,
                                                                     exposure_split=exposure_split(s, rs)),
        impact=dict(metric='estimated_context_exposure_tokens', value=exposure, qualifier='estimate' if bounded_all else 'upper_bound',
                    share_of_window_input=share, basis='candidate; result chars/4 x later assistant turns, not savings'),
        action=action, reason='Observable pattern in recorded tool results; it is a candidate, not a confirmed inefficiency',
        tradeoffs=['A narrower or reused result can omit information the task needed'],
        verification=experiment('paired_configuration_comparison', 'current tool use', 'narrowed or reused results',
                                commands=['tokenscope tools']),
        limitations=lims + ['Token footprint estimated from characters (chars/4)'], inspect=['tokenscope tools'],
        sessions=[r['session'] for r in rs])


# ---- project scope (tokenscope optimise --project) -------------------------------------------------------------------

def project_table(s):
    """{label: dict(attribution, sessions, calls, input, cache_write, results, result_tokens)} over the snapshot's rows;
    sessions that cannot be attributed (not in state.db, home folder, no session id) are reported under `unallocated`."""
    tab, un = {}, dict(calls=0, sessions=set())
    for r in s.rows:
        label, attr = s.project_of(r['session_id'])
        if attr == 'unavailable':
            un['calls'] += 1
            un['sessions'].add(r['session_id'])
            continue
        t = tab.setdefault(label, dict(attribution=attr, sessions=set(), calls=0, input=0, cache_write=0, results=0, result_tokens=0))
        t['sessions'].add(r['session_id'])
        t['calls'] += 1
        if usage_known(r):
            t['input'] += r['input_tokens']
            t['cache_write'] += r['cache_write_tokens'] or 0
        if attr == 'inferred':
            t['attribution'] = 'inferred'  # a project is only as well attributed as its weakest session
    for r in s.rs:
        label, attr = s.project_of(r['session'])
        if label in tab and attr != 'unavailable':
            tab[label]['results'] += 1
            tab[label]['result_tokens'] += r['chars'] // 4
    return tab, un


def r14_project(s, name):
    """Findings for project `name` against comparable projects of the same window. Only with reliable attribution: >= 80% of
    calls attributed (explicit or inferred), >= 2 comparable projects with enough calls. Unallocated calls are never
    assigned to any project."""
    tab, un = project_table(s)
    label = next((k for k in tab if k.lower() == name.lower()), None)
    attributed = sum(t['calls'] for t in tab.values())
    total = attributed + un['calls']
    if label is None or not total or attributed / total < R14_MIN_ATTRIBUTED or tab[label]['calls'] < R14_MIN_CALLS:
        return []
    me = tab[label]
    comps = {k: t for k, t in tab.items() if k != label and t['calls'] >= R14_MIN_CALLS}
    level = 'observed' if me['attribution'] == 'explicit' else 'inferred'
    base = dict(project=clean(label), project_attribution=me['attribution'], comparable_projects=len(comps),
                attributed_share_of_calls=_share(attributed, total), unallocated_calls=un['calls'], window_days=s.days)
    out, sess = [], list(me['sessions'])
    med = lambda xs: sorted(xs)[len(xs) // 2] if len(xs) % 2 else sum(sorted(xs)[len(xs) // 2 - 1:len(xs) // 2 + 1]) / 2  # noqa: E731
    if len(comps) >= R14_MIN_COMPARABLE and me['input']:
        rate = me['cache_write'] / me['input']
        crates = [t['cache_write'] / t['input'] for t in comps.values() if t['input']]
        if len(crates) >= R14_MIN_COMPARABLE and rate >= R14_MIN_WRITE_RATE and me['cache_write'] >= R14_MIN_WRITE_TOKENS \
                and rate >= R14_RATIO * max(med(crates), 1e-9):
            share = _share(me['cache_write'], s.input_total)
            out.append(finding(
                'R14', ('cache_writes', label), category='project', title=f'Project {clean(label)} writes the cache disproportionately often',
                status=_tier_by_share(share), level=level, scope=dict(source=s.source, project=clean(label), project_attribution=me['attribution']),
                observation=dict(base, cache_write_rate=round(rate, 4), comparable_median_cache_write_rate=round(med(crates), 4),
                                 cache_write_tokens=me['cache_write'], calls=me['calls']),
                impact=dict(metric='cache_write_tokens', value=me['cache_write'], qualifier='observed', share_of_window_input=share,
                            basis='ledger cache-write tokens of this project\'s calls; the rate is compared with other projects of the same window'),
                action='Look at what rewrites this project\'s prompt prefix (injected context, pruning, tool or system changes); R04 in project scope names the pattern.',
                reason=f'Its cache-write share of input is at least {R14_RATIO:g}x the median of comparable projects',
                tradeoffs=['Projects differ in work type; a higher rewrite rate can be intended (new files, frequent context changes)'],
                verification=experiment('before_after_with_outcomes', 'current working pattern', 'steadier prefix for this project',
                                        metric='cache_write_tokens per verified success', commands=['tokenscope waste']),
                limitations=['Association with the project, not a cause', 'Routes that do not report cache writes are not counted',
                             'Project comes from state.db session metadata; unallocated work is excluded from every project'],
                inspect=['tokenscope projects', 'tokenscope waste'], sessions=sess))
    rm = [t['result_tokens'] / t['results'] for t in comps.values() if t['results'] >= R14_MIN_RESULTS]
    if me['results'] >= R14_MIN_RESULTS and len(rm) >= R14_MIN_COMPARABLE:
        mean = me['result_tokens'] / me['results']
        if mean >= R14_MIN_MEAN_TOKENS and mean >= R14_RATIO * max(med(rm), 1e-9):
            out.append(finding(
                'R14', ('tool_output', label), category='project', title=f'Project {clean(label)} tool outputs are larger than in comparable projects',
                status='observation', level=level, scope=dict(source=s.source, project=clean(label), project_attribution=me['attribution']),
                observation=dict(base, mean_result_est_tokens=round(mean), comparable_median_mean_result_est_tokens=round(med(rm)),
                                 results=me['results']),
                impact=dict(metric='mean_result_est_tokens', value=round(mean), qualifier='estimate', share_of_window_input=None,
                            basis='mean tool result chars/4 per result; compared with other projects\' means'),
                action='Check which tools return the large results in this project (tokenscope tools in project scope) and narrow them.',
                reason=f'Its mean tool result is at least {R14_RATIO:g}x the median of comparable projects',
                tradeoffs=['Projects differ in tooling and task type; large outputs can be necessary'],
                verification=experiment('paired_configuration_comparison', 'current tool settings', 'result limits for this project',
                                        commands=['tokenscope tools --json']),
                limitations=['Token footprint estimated from characters (chars/4)', 'Association with the project, not a cause',
                             'Only tool results with a known session are attributed'],
                inspect=['tokenscope tools'], sessions=sess))
    return out


def project_block(s, name):
    """The `project` section of the document: how the window's calls were attributed and what was left unallocated."""
    tab, un = project_table(s)
    attributed = sum(t['calls'] for t in tab.values())
    total = attributed + un['calls']
    attr_sessions = dict(explicit=0, inferred=0, unavailable=len(un['sessions']))
    for t in tab.values():
        attr_sessions[t['attribution']] += len(t['sessions'])
    label = next((k for k in tab if k.lower() == name.lower()), None)
    status = 'ok' if label else 'attribution_unavailable' if not tab else 'not_found'
    return dict(requested=clean(name), status=status, attribution_sessions=attr_sessions,
                unallocated=dict(calls=un['calls'], share_of_calls=_share(un['calls'], total),
                                 note='calls whose session has no state.db project (Claude Code and SDK sources, home folder, sessions missing from state.db); '
                                      'never assigned to any project'),
                attribution_note='explicit = git repository root recorded; inferred = working-directory base name only; unavailable = neither',
                projects=[dict(project=clean(k), attribution=t['attribution'], sessions=len(t['sessions']), calls=t['calls'])
                          for k, t in sorted(tab.items(), key=lambda kv: (-kv[1]['calls'], kv[0]))[:10]])


RULES = (r01_tool_output, r02_repeated_reads, r03_context_growth, r04_cache_rebuilds, r05_model_allocation,
         r06_delegation, r07_failures, r08_anomalies, r09_budgets, r10_quality, r12_compression, r13_latency, r15_tool_candidates)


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
            # group scope values are string lists in the schema; flags such as R15's `candidate` become 'true'/'false'
            scope.setdefault(k, set()).update(str(x).lower() if isinstance(x, bool) else str(x) for x in (v if isinstance(v, list) else [v]))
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
        additive=False, note='impact is the primary finding\'s alone; related findings describe the same sessions and are not added',
        **({'configuration': p['configuration']} if p.get('configuration') else {}))


def _finite(v, path='$'):
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError(f'non-finite number at {path}')
    if isinstance(v, dict):
        for k, x in v.items():
            _finite(x, f'{path}.{k}')
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _finite(x, f'{path}[{i}]')


def valid_project(name):
    """A project is named by a plain label (a directory base name): never a path."""
    return isinstance(name, str) and 0 < len(name) <= 64 and not re.search(r'[\\/]', name) and not _CTRL.search(name)


def build(home, only=None, days=7, now=None, source='hermes', claude_dir=None, multipliers=None, rules=None, snap=None, project=None):
    s = snap or Snapshot(home, only, days, now, source, claude_dir, multipliers)
    fs, errors, proj, full = [], [], None, s
    if project is not None:
        if not valid_project(project):
            raise ValueError('project must be a plain name, not a path')
        proj = project_block(full, project)
        # not found / nothing attributable: the view is empty, no rule runs and nothing is assigned to the project
        s = full.for_project(project)
    for rule in (rules or RULES) if proj is None or proj['status'] == 'ok' else ():
        try:
            fs += rule(s)
        except Exception as e:  # noqa: BLE001 - one broken rule must not hide the others; it is reported
            errors.append(dict(rule=rule.__name__.split('_')[0].upper(), error=type(e).__name__))
    if proj is not None and proj['status'] == 'ok':
        try:
            fs += r14_project(full, project)
        except Exception as e:  # noqa: BLE001
            errors.append(dict(rule='R14', error=type(e).__name__))
        label, attr = next((full.project_of(sid) for sid in s.by_session), (clean(project), 'unavailable'))
        for f in fs:  # a project-scoped finding is a different subject from the same rule over all work
            f['scope'].setdefault('project', clean(label))
            f['scope'].setdefault('project_attribution', attr)
            f['id'] = _fid(f['rule'], f['id'], label.lower())
    for f in fs:  # resource profile of the finding's own sessions (additive presentation field)
        p = pressure(s, f['_sessions']) if f['_sessions'] else None
        if p:
            f['impact']['pressure'] = p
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
               usage_context=usage_context(s) if s.rows else None,
               coverage=coverage(s), capabilities=capabilities(s), findings=fs, groups=groups,
               conclusion=('no_data' if not s.rows else 'recommendations' if actionable else
                           'observations_only' if fs else 'no_supported_recommendation'),
               rule_errors=errors,
               notes=['impacts are not additive: findings can describe the same calls (see overlaps_with and groups)',
                      'weighted units are a proxy, not billing; subscription plan, quota and remaining capacity are not visible',
                      'nothing is changed or run automatically'])
    if proj is not None:
        doc['project'] = proj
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
            + (f' ({_pct(share)} of window)' if share is not None else '')
            + (' [proxy, not billing]' if 'weighted' in i['metric'] else ''))


def _pressure_line(f):
    p = f['impact'].get('pressure')
    if not p:
        return None
    parts = [(f'cache writes {_pct(p[k])} of input' if k == 'cache_write_share_of_input' else
              f'uncached input {_pct(p[k])}' if k == 'uncached_input_share_of_input' else f'output {_pct(p[k])} of tokens')
             for k in ('cache_write_share_of_input', 'uncached_input_share_of_input', 'output_share_of_tokens')]
    top = p.get('top_session_share_of_weighted')
    return ('Pressure in these sessions: ' + ' · '.join(parts)
            + (f'; top session {_pct(top)} of their weighted units' if top is not None else '') + ' (observed)')


def _config_lines(f, full):
    out = []
    for c in f.get('configuration', ()):
        obs = ', '.join(f"{o['profile']}: {o['value'] if o['state'] in ('set', 'default') and 'value' in o else o['state']}"
                        + (' (Hermes default)' if o['state'] == 'default' else '') for o in c['observed'])
        out.append(f"  Setting {c['key']} [{c['mode']}; Hermes {c['hermes_version'] or 'version unknown'}, verified against {c['verified_against']}]: {obs}")
        if full or c['mode'] == 'conditional':
            out += [f"    {c['intervention']}"]
        if full:
            out += [f'    risk: {x}' for x in c['consequences']] + [f"    verify: {c['verification']}"]
            out += [f'    rollback: {x}' for x in c['rollback']] + [f"    {c['note']}"]
    return out


def render_finding(f, full=False):
    lines = [f"PRIORITY {f['priority']}  [{_TIER_TEXT[f['status']]}]  {f['id']}", f"  {clean(f['title'], 120)}"]
    sc = ', '.join(f"{k} {clean(', '.join(v) if isinstance(v, list) else v)}" for k, v in f['scope'].items() if k != 'source')
    if sc:
        lines.append(f'  Scope: {sc}')
    imp = _impact_line(f)
    if imp:
        lines.append(f'  {imp}')
    pl = _pressure_line(f)
    if pl:
        lines.append(f'  {pl}')
    lines += [f"  Evidence: {_LEVEL_TEXT[f['evidence_level']]}", f"  Action: {f['recommendation']['action']}"]
    lines += _config_lines(f, full)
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
    p = doc.get('project')
    if p:
        a, u = p['attribution_sessions'], p['unallocated']
        lines += [f"Project: {clean(p['requested'])} ({p['status'].replace('_', ' ')})",
                  f"  sessions by attribution: {a['explicit']} explicit, {a['inferred']} inferred, {a['unavailable']} unavailable",
                  f"  unallocated (never assigned to a project): {u['calls']:,} calls ({_pct(u['share_of_calls'])})", '']
        if p['status'] != 'ok':
            return '\n'.join(lines + [('No session of this window could be attributed to any project (state.db session metadata is needed)'
                                       if p['status'] == 'attribution_unavailable' else
                                       'No such project in this window. Known: ' + (', '.join(x['project'] for x in p['projects']) or 'none')) + '.'])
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
    u = doc.get('usage_context')
    if u:
        b = u['baseline']
        lines += ['', 'Workload (your own observed usage)',
                  f"  {_n(u['weighted_units'])} weighted units (proxy, not billing), {_n(u['weighted_per_active_day'])} per active day over {u['active_days']} day(s)"
                  + (f"; {b['change_ratio']:+.0%} vs your own {b['active_days']} earlier active days ({_n(b['weighted_per_active_day'])}/day)" if b['change_ratio'] is not None
                     else '; no baseline yet (needs earlier active days of your own)')]
        k = u['concentration']
        if k['top_session_share_of_weighted'] is not None:
            lines.append(f"  Largest session: {_pct(k['top_session_share_of_weighted'])} of weighted units across {k['sessions']} sessions"
                         + (f"; largest project {k['top_project']}: {_pct(k['top_project_share_of_weighted'])}" if k['top_project'] else ''))
        v = u['verified']
        lines.append(f"  Per verified success: {_n(v['weighted_per_verified_success'])} weighted units" if v['weighted_per_verified_success'] is not None
                     else f"  Per verified success: not stated ({v['joined_tasks']} of {v['min_tasks']} joined tasks needed)")
        lines.append('  Subscription quota: not observable here. ' + u['note'])
        lines.append('')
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
    project = getattr(args, 'project', None)
    if project is not None and not valid_project(project):
        print('tokenscope optimise: --project takes a project name (a directory base name), not a path.')
        return 2
    doc = build(home, args.profile, args.days, source=args.source, claude_dir=args.claude_dir, multipliers=args.multipliers, project=project)
    if project is not None and doc['project']['status'] == 'not_found' and not args.json:
        print(render(doc))
        return 2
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
