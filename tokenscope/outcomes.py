"""`tokenscope outcomes`: join pass/fail results from an existing runner to weighted cost. Association, not proof;
weighted units are a proxy, not money."""

import contextlib
import datetime
import json
import math
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from xml.parsers import expat
from collections import defaultdict

from . import attrib, export, sources
from .core import identifier
from .diagnose import DEFAULT_WEIGHTS, LABEL

Z95 = 1.959963984540054
UNDEFINED = 'undefined: 0 joined successes'
MIN_RELIABLE_N = 30  # rule of thumb for "enough joined tasks", not a statistical test
MIXED_SHARE = 0.8  # a task belongs to a model/profile only if it carries at least this share of its known weighted units
KINDS = ('test', 'exit', 'review', 'user', 'eval')
MAX_LABELS = 16
MAX_BYTES = 64 * 1024 * 1024  # larger store / result files are refused
CLOCK_SLACK = 300  # seconds a recorded_at may lie in the future before --since refuses it
LOCK_WAIT = 10.0
IGNORABLE = ('score', 'kind', 'labels', 'recorded_at')
STORE = ('tokenscope', 'outcomes.jsonl')
_DTD = re.compile(r'<!\s*(DOCTYPE|ENTITY)', re.I)
_ENCODING = re.compile(r'^\s*<\?xml[^>]*?encoding\s*=\s*["\']([^"\']+)', re.I)


# Hermes' approval bypass. Commands TokenScope runs for the user (`outcome run`, `eval run`, `compress-experiment
# run`) must not inherit YOLO mode from an agent that launched TokenScope, so a Hermes they start still asks for
# approval (catalog rule 12). Session markers (cron, gateway, interactive) are kept: removing them could make a
# child Hermes wait for a person who is not there.
NO_INHERIT = frozenset({'HERMES_YOLO_MODE'})


def child_env():
    """os.environ for a command TokenScope starts, without the approval-bypass variables in NO_INHERIT."""
    return {k: v for k, v in os.environ.items() if k.upper() not in NO_INHERIT}


class InputError(ValueError):
    pass


class NoOutcomes(InputError):
    """No outcome store, or no outcomes in the window: nothing recorded yet, not a malformed input."""


class StoreError(OSError):
    """The store directory or lock cannot be used (exit 3, never 'id already recorded')."""


def _is_windows():
    return os.name == 'nt'


def _ts(v):
    """Epoch seconds from a number, numeric string or ISO-8601 (naive = local time, like `experiment`)."""
    if isinstance(v, bool) or v is None:
        raise ValueError('bad time')
    if isinstance(v, (int, float)):
        t = float(v)
    else:
        try:
            t = float(v)
        except (TypeError, ValueError):
            try:
                t = datetime.datetime.fromisoformat(str(v).strip().replace('Z', '+00:00')).timestamp()
            except (OSError, OverflowError):  # before 1970 or past year 9999 on Windows
                raise ValueError('bad time') from None
    if not math.isfinite(t):
        raise ValueError('bad time')
    return t


def _score(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1:
        raise ValueError('score must be a finite number in [0, 1]')
    return float(v)


def _kind(v):
    if v not in KINDS:
        raise ValueError('kind must be one of ' + '|'.join(KINDS))
    return v


def _labelset(v):
    if not isinstance(v, dict) or len(v) > MAX_LABELS:
        raise ValueError(f'labels must be an object of at most {MAX_LABELS} string pairs')
    if any(not identifier(k) or not identifier(x) for k, x in v.items()):
        raise ValueError('label keys and values must be identifiers (letters, digits, _.:/@+-; no free text)')
    return dict(v)


_FIELDS = dict(score=_score, kind=_kind, labels=_labelset, recorded_at=_ts)


def _extras(score=None, kind=None, labels=None):
    """Validated (score, kind, labels) for the store; ValueError says why not."""
    return tuple(None if v is None else _FIELDS[n](v) for n, v in (('score', score), ('kind', kind), ('labels', labels)))


def _task(id_, passed, sid=None, start=None, end=None, score=None, kind=None, labels=None):
    t = dict(id=id_, passed=passed, session_id=sid if isinstance(sid, str) and sid else None, start=None, end=None,
             score=score, kind=kind, labels=labels, score_out_of_range=False, ignored=[])
    if start is not None and end is not None:
        try:
            t['start'], t['end'] = _ts(start), _ts(end)
        except ValueError:
            t['start'] = t['end'] = None
        if t['start'] is not None and t['end'] < t['start']:
            t['start'] = t['end'] = None
    return t


def _loads(text):
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError('JSON nested too deeply') from None


def parse_jsonl(text, strict=False):
    """strict (the store): an invalid score/kind/labels/recorded_at is an error. Otherwise (a runner's --results file)
    it is left unset and counted in the task's `ignored`."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            o = _loads(line)
        except ValueError:
            raise InputError(f'line {n}: invalid JSON') from None
        if not isinstance(o, dict) or not isinstance(o.get('id'), str) or not isinstance(o.get('passed'), bool):
            raise InputError(f'line {n}: need {{"id": str, "passed": bool}}')
        if ('started_at' in o) != ('ended_at' in o):
            raise InputError(f'line {n}: started_at and ended_at go together')
        try:
            t = _task(o['id'], o['passed'], o.get('session_id'), o.get('started_at'), o.get('ended_at'))
            if 'started_at' in o and t['start'] is None:
                raise ValueError
        except ValueError:
            raise InputError(f'line {n}: bad started_at/ended_at') from None
        t['recorded_at'] = None
        for name, check in _FIELDS.items():
            if name not in o or (o[name] is None and name != 'recorded_at'):
                continue
            try:
                t[name] = check(o[name])
            except ValueError as e:
                if strict:
                    raise InputError(f'line {n}: {e}') from None
                t['ignored'].append(name)
        out.append(t)
    return out


def parse_junit(text):
    if _DTD.search(text):
        raise InputError('XML with a DOCTYPE or ENTITY declaration is rejected')
    enc = _ENCODING.match(text)
    if enc and enc.group(1).lower().replace('_', '-') not in ('utf-8', 'utf8', 'us-ascii', 'ascii'):
        raise InputError(f'XML encoding {enc.group(1)!r} is rejected (use UTF-8)')  # expat honours it; the DTD guard must see the bytes

    def refuse(*_):
        raise InputError('XML with a DOCTYPE or ENTITY declaration is rejected')

    data = text.encode('utf-8')
    guard = expat.ParserCreate()  # expat-level guard: sees the same bytes, with the same encoding handling, as ET
    guard.StartDoctypeDeclHandler = guard.EntityDeclHandler = refuse
    try:
        guard.Parse(data, True)
        root = ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as e:
        raise InputError(f'invalid XML: {e}') from None
    out = []
    for tc in root.iter('testcase'):
        kids = {c.tag for c in tc}
        if 'skipped' in kids:
            continue
        sid = next((p.get('value') for p in tc.iterfind('properties/property') if p.get('name') == 'hermes_session_id'), None)
        start = end = None
        try:
            if tc.get('timestamp') and tc.get('time'):
                start = _ts(tc.get('timestamp'))
                end = start + float(tc.get('time'))
        except ValueError:
            start = end = None
        name = tc.get('name') or ''
        out.append(_task(f"{tc.get('classname')}.{name}" if tc.get('classname') else name, not kids & {'failure', 'error'}, sid, start, end))
    return out


def parse_promptfoo(data):
    res = data.get('results') if isinstance(data, dict) else None
    items = res.get('results') if isinstance(res, dict) else res
    if not isinstance(items, list):
        raise InputError('promptfoo JSON: expected results.results[]')
    out = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not isinstance(it.get('success'), bool):
            raise InputError(f'promptfoo result {i}: missing boolean "success"')
        tc = it.get('testCase') if isinstance(it.get('testCase'), dict) else {}
        sid = None
        for d in (it.get('metadata'), tc.get('metadata'), it.get('vars'), tc.get('vars')):
            if isinstance(d, dict) and isinstance(d.get('hermes_session_id'), str):
                sid = d['hermes_session_id']
                break
        id_ = it.get('id') or it.get('description') or tc.get('description') or f'test-{it.get("testIdx", i)}'
        t = _task(str(id_), it['success'], sid)
        sc = it.get('score')
        if isinstance(sc, (int, float)) and not isinstance(sc, bool):  # promptfoo scores can exceed 1: not clamped
            try:
                t['score'] = _score(sc)
            except ValueError:
                t['score_out_of_range'] = True
        out.append(t)
    return out


def _read_text(path, encoding):
    with open(path, 'rb') as f:  # cap bytes, not characters
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise InputError(f'{path}: larger than {MAX_BYTES >> 20} MiB')
    return data.decode(encoding).replace('\r\n', '\n').replace('\r', '\n')  # as text-mode open() did


def parse_file(path, fmt='auto', strict=False):
    try:
        text = _read_text(path, 'utf-8-sig')
    except InputError:
        raise
    except (OSError, UnicodeDecodeError) as e:
        raise InputError(f'{path}: unreadable ({type(e).__name__})') from None
    try:
        if fmt == 'auto':
            head = text.lstrip()[:1]
            data = None
            if head == '<':
                fmt = 'junit'
            else:
                try:
                    data = _loads(text)
                except ValueError:
                    pass
                fmt = 'promptfoo' if isinstance(data, dict) and 'results' in data else 'jsonl'
        if fmt == 'junit':
            return parse_junit(text)
        if fmt == 'promptfoo':
            try:
                return parse_promptfoo(_loads(text))
            except ValueError as e:
                if isinstance(e, InputError):
                    raise
                raise InputError('invalid JSON') from None
        return parse_jsonl(text, strict)
    except RecursionError:
        raise InputError('nested too deeply') from None
    except InputError as e:
        raise InputError(f'{path}: {e}') from None


def load_tasks(paths, fmt='auto'):
    tasks, seen = [], set()
    for p in paths:
        for t in parse_file(p, fmt):
            if t['id'] in seen:
                raise InputError(f'duplicate task id {t["id"]!r}: ids must be unique within a result set')
            seen.add(t['id'])
            tasks.append(t)
    if not tasks:
        raise InputError('no tasks found in ' + ', '.join(map(str, paths)))
    return tasks


def store_path(home):
    return home.joinpath(*STORE)


def load_store(home, since_days=None, now=None):
    """(tasks, stats). Duplicate ids (a crash or an older tool) keep the LAST line and are counted."""
    path = store_path(home)
    if not path.is_file():
        raise NoOutcomes(f'no outcome store at {path}; record outcomes with `tokenscope outcome record|run` or pass --results')
    try:
        lines = _read_text(path, 'utf-8-sig').split('\n')  # not splitlines(): U+2028 etc. are not line ends
    except (OSError, UnicodeDecodeError) as e:
        raise InputError(f'cannot read {path} ({type(e).__name__})') from None
    # A line that is not JSON at all is a torn write (a crash mid-append): skip and count it, keeping line numbers, so
    # one crash cannot make the store unreadable. A line that parses but breaks the schema is still an error.
    kept = [x if not x.strip() or _is_json(x) else '' for x in lines]
    parsed = parse_jsonl('\n'.join(kept), strict=True)
    tasks = list({t['id']: t for t in parsed}.values())
    stats = dict(duplicates_ignored=len(parsed) - len(tasks), unreadable_lines=sum(1 for a, b in zip(lines, kept) if a != b))
    if since_days is not None:
        now = time.time() if now is None else now
        cut = now - since_days * 86400
        stats['future_recorded_at'] = sum(t['recorded_at'] is not None and t['recorded_at'] > now + CLOCK_SLACK for t in tasks)
        tasks = [t for t in tasks if t['recorded_at'] is not None and cut <= t['recorded_at'] <= now + CLOCK_SLACK]
    if not tasks:
        raise NoOutcomes(f'no outcomes in {path}' + (f' recorded in the last {since_days:g} days' if since_days is not None else ''))
    return tasks, stats


def _key(r):
    return (r['profile'], r['event_id'])


def subtree_rows(rows, meta, multipliers=None):
    """session -> [(row key, weighted units or None when usage is unknown)] of that session plus every delegated
    descendant (attrib._root logic, inverted). Only sessions with at least one ledger row below them appear."""
    own = defaultdict(list)
    for r in rows:
        if r['session_id']:
            own[r['session_id']].append((_key(r), attrib.weighted_or_none(r, DEFAULT_WEIGHTS, multipliers, meta)))
    tree = defaultdict(list)
    for sid, items in own.items():
        seen = set()
        while sid is not None and sid not in seen:
            seen.add(sid)
            tree[sid] += items
            sid = (meta.get(sid) or {}).get('parent')
    return tree


def _attach(t, items):
    """Cost of a task from its rows: unknown rows are never 0. No known row -> unjoined ('usage not reported')."""
    known = {k: w for k, w in items if w is not None}
    if not known:
        t['unjoined'] = 'usage not reported'
        t['usage_unknown'] = True
        return
    t.update(cost=sum(known.values()), rowweights=known, unknown_rows=len(items) - len(known))


def join(tasks, rows, meta, multipliers=None, window_profiles=None):
    """Copy of tasks with 'cost' (weighted units) or None plus 'unjoined' reason. Never assigns a cost it cannot tie.
    Session joins follow delegation across every profile; `window_profiles` only limits time-window joins."""
    tree = subtree_rows(rows, meta, multipliers)
    info = {_key(r): (r.get('model') or (meta.get(r['session_id']) or {}).get('model') or 'unknown', r['profile']) for r in rows}
    wrows = [(r['started_at'], _key(r), attrib.weighted_or_none(r, DEFAULT_WEIGHTS, multipliers, meta)) for r in rows
             if not window_profiles or r['profile'] in window_profiles]
    out = []
    for t in tasks:
        t = dict(t, cost=None, unjoined=None, usage_unknown=False)
        if t['session_id']:
            if t['session_id'] in tree:
                _attach(t, tree[t['session_id']])
            else:
                t['unjoined'] = 'session has no ledger rows'
        elif t['start'] is not None:
            hit = [(k, w) for s, k, w in wrows if t['start'] <= s <= t['end']]
            if hit:
                _attach(t, hit)
            else:
                t['unjoined'] = 'no ledger calls in the time window'
        else:
            t['unjoined'] = 'no session id or time window'
        t['rowmeta'] = {k: info[k] for k in t.get('rowweights') or ()}  # key -> (model, profile)
        out.append(t)
    return out


def wilson(k, n):
    if n == 0:
        return None
    p, z2 = k / n, Z95 ** 2
    d = 1 + z2 / n
    c, h = (p + z2 / (2 * n)) / d, Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / d
    return [max(0.0, c - h), min(1.0, c + h)]


def _ratio(tasks):
    s = sum(t['passed'] for t in tasks)
    return sum(t['cost'] for t in tasks) / s if s else None


def _qratio(tasks):
    s = sum(t['score'] for t in tasks)
    return sum(t['cost'] for t in tasks) / s if s > 0 else None


def _percentile(xs, q):
    xs = sorted(xs)
    pos = q * (len(xs) - 1)
    lo = int(pos)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (pos - lo)


def _interval(stat, tasks, seed, resamples):
    """95% percentile bootstrap of stat(sample) over tasks; resamples where stat is undefined are skipped."""
    if len(tasks) < 2:
        return None, 0
    rng, vals = random.Random(seed), []
    for _ in range(resamples):
        v = stat([tasks[rng.randrange(len(tasks))] for _ in tasks])
        if v is not None:
            vals.append(v)
    return ([_percentile(vals, 0.025), _percentile(vals, 0.975)] if vals else None), resamples - len(vals)


def report(tasks, seed=0, resamples=2000):
    """tasks: output of join()."""
    joined = [t for t in tasks if t['cost'] is not None]
    passed = sum(t['passed'] for t in tasks)
    succ = sum(t['passed'] for t in joined)
    rw, uses = {}, defaultdict(int)  # each ledger row counts once in the total, however many tasks cover it
    for t in joined:
        rw.update(t.get('rowweights') or {})
        for k in t.get('rowweights') or ():
            uses[k] += 1
    total = sum(rw.values()) if rw else sum(t['cost'] for t in joined)
    overlap = sum(any(uses[k] > 1 for k in t.get('rowweights') or ()) for t in joined)
    cps = total / succ if succ else None
    scored = [t for t in joined if t.get('score') is not None]
    ssum = sum(t['score'] for t in scored)
    qtotal = sum({k: w for t in scored for k, w in (t.get('rowweights') or {}).items()}.values()) if any(
        t.get('rowweights') for t in scored) else sum(t['cost'] for t in scored)
    qpp = qtotal / ssum if scored and ssum > 0 else None
    qci = _interval(_qratio, scored, seed, resamples)[0] if qpp is not None and not _overlap(scored) else None
    # The bootstrap resamples tasks with their own costs; when tasks share calls those costs double count, so an interval
    # would not describe the deduplicated point estimate. Withhold it rather than print one that need not contain it.
    ci, skipped = (_interval(_ratio, joined, seed, resamples) if cps is not None and not overlap else (None, 0))
    return dict(label=LABEL, note='weighted proxy units, not money; association, not proof of cause',
                tasks=len(tasks), passed=passed, failed=len(tasks) - passed, unjoined=len(tasks) - len(joined),
                unknown_usage=sum(bool(t.get('usage_unknown')) for t in tasks),
                ignored_fields={n: sum(n in t.get('ignored', ()) for t in tasks) for n in IGNORABLE},
                unjoined_tasks=[dict(id=t['id'], reason=t['unjoined']) for t in tasks if t['cost'] is None],
                joined=len(joined), joined_successes=succ, total_weighted=round(total, 2),
                partially_unknown=sum(bool(t.get('unknown_rows')) for t in joined), overlapping_tasks=overlap,
                mean_weighted_per_task=round(sum(t['cost'] for t in joined) / len(joined), 2) if joined else None,
                weighted_per_success=None if cps is None else round(cps, 2),
                weighted_per_success_text=UNDEFINED if cps is None else f'{cps:,.1f}',
                weighted_per_success_ci95=None if ci is None else [round(x, 2) for x in ci],
                bootstrap=dict(method='percentile', seed=seed, resamples=resamples, undefined_resamples=skipped),
                scored_tasks=len(scored), score_out_of_range=sum(bool(t.get('score_out_of_range')) for t in tasks),
                weighted_per_quality_point=None if qpp is None else round(qpp, 2),
                weighted_per_quality_point_text=('undefined: no scored tasks' if not scored else 'undefined: scores sum to 0')
                if qpp is None else f'{qpp:,.1f}',
                weighted_per_quality_point_ci95=None if qci is None else [round(x, 2) for x in qci],
                small_sample=len(joined) < MIN_RELIABLE_N, min_reliable_n=MIN_RELIABLE_N,
                pass_rate=round(passed / len(tasks), 4) if tasks else None,
                pass_rate_wilson95=None if not tasks else [round(x, 4) for x in wilson(passed, len(tasks))])


def _dominant(t, i):
    """Model (i=0) or profile (i=1) carrying the largest share of the task's known weighted units, else 'mixed'."""
    by = defaultdict(float)
    for k, w in t['rowweights'].items():
        by[t['rowmeta'][k][i]] += w
    if not by:
        return 'unknown'
    total = sum(by.values())
    name = max(sorted(by), key=by.get)
    return name if (by[name] / total if total > 0 else 1 / len(by)) >= MIXED_SHARE else 'mixed'


def group_of(t, by):
    if by == 'kind':
        return t.get('kind') or 'unspecified'  # by kind/label every task counts, joined or not
    if by.startswith('label:'):
        return (t.get('labels') or {}).get(by[6:]) or '(none)'
    if t['cost'] is None:
        return 'unknown usage' if t.get('usage_unknown') else 'unjoined'
    return _dominant(t, by == 'profile')


def grouped(tasks, by, seed=0, resamples=2000):
    """Per-group report blocks. Pass rate covers every task of the group; cost metrics only its joined tasks (with
    their n). Each group counts joined / unjoined (no calls) / unknown-usage tasks."""
    gs = defaultdict(list)
    for t in tasks:
        gs[group_of(t, by)].append(t)
    keys = ('tasks', 'passed', 'joined', 'unknown_usage', 'joined_successes', 'weighted_per_success', 'weighted_per_success_text',
            'weighted_per_success_ci95', 'scored_tasks', 'weighted_per_quality_point', 'weighted_per_quality_point_text',
            'weighted_per_quality_point_ci95', 'overlapping_tasks', 'small_sample', 'pass_rate', 'pass_rate_wilson95')
    out = []
    for g in sorted(gs, key=lambda g: (g in ('unjoined', 'unknown usage', 'mixed', 'unspecified', '(none)'), -len(gs[g]), g)):
        r = report(gs[g], seed, resamples)
        out.append(dict(group=g, successes=r['passed'], unjoined=r['unjoined'] - r['unknown_usage'], **{k: r[k] for k in keys}))
    return dict(by=by, groups=out, mixed_share_threshold=MIXED_SHARE if by in ('model', 'profile') else None,
                note='model/profile: a task goes to the model/profile carrying >= the threshold share of its known weighted units, else mixed; '
                     'no calls joined = group unjoined, joined but no call with known usage = group unknown usage (counted, no cost). '
                     'kind/label: every task is grouped by its kind/label; pass rate covers all of them, cost only the joined ones')


def paired(base, cur, seed=0, resamples=2000):
    """Difference in weighted-per-success (current - baseline) over joined task ids present in both sets."""
    b = {t['id']: t for t in base if t['cost'] is not None}
    pairs = [(b[t['id']], t) for t in cur if t['cost'] is not None and t['id'] in b]
    bs, cs = _ratio([p[0] for p in pairs]), _ratio([p[1] for p in pairs])
    out = dict(note='association, not proof: tasks differ only by what you changed if you changed one thing',
               paired_tasks=len(pairs), baseline_weighted_per_success=None if bs is None else round(bs, 2),
               current_weighted_per_success=None if cs is None else round(cs, 2), difference=None, ci95=None)
    if bs is None or cs is None:
        out['difference_text'] = ('no paired tasks' if not pairs
                                  else UNDEFINED + ' in ' + ('baseline' if bs is None else 'current') + ' pairs')
        return out
    out['difference'] = round(cs - bs, 2)
    out['difference_text'] = f'{cs - bs:+,.1f}'
    out['overlapping_tasks'] = _overlap([p[0] for p in pairs]) + _overlap([p[1] for p in pairs])
    if out['overlapping_tasks']:  # per-task costs double count shared calls; see report()
        out['ci_note'] = 'no interval: tasks share calls'
        return out
    ci, skipped = _interval(lambda ps: _diff(ps), pairs, seed, resamples)
    out['ci95'] = None if ci is None else [round(x, 2) for x in ci]
    out['undefined_resamples'] = skipped
    return out


def _overlap(tasks):
    """Number of tasks that share at least one ledger row with another task in the same set."""
    uses = defaultdict(int)
    for t in tasks:
        for k in t.get('rowweights') or ():
            uses[k] += 1
    return sum(any(uses[k] > 1 for k in t.get('rowweights') or ()) for t in tasks)


def _diff(ps):
    b, c = _ratio([p[0] for p in ps]), _ratio([p[1] for p in ps])
    return None if b is None or c is None else c - b


def render(r, base=None):
    lines = [f"tokenscope outcomes: weighted proxy units, not money ({r['label']}); association, not proof",
             f"tasks {r['tasks']} (passed {r['passed']}, failed {r['failed']}, unjoined {r['unjoined']}); "
             f"pass rate {r['pass_rate']:.1%}, Wilson 95% {r['pass_rate_wilson95'][0]:.1%}-{r['pass_rate_wilson95'][1]:.1%}",
             f"joined tasks {r['joined']}: total {r['total_weighted']:,} weighted, mean per task "
             f"{'n/a' if r['mean_weighted_per_task'] is None else format(r['mean_weighted_per_task'], ',')}",
             f"weighted per verified success: {r['weighted_per_success_text']}" + (
                 f" (bootstrap 95% {r['weighted_per_success_ci95'][0]:,}-{r['weighted_per_success_ci95'][1]:,}, "
                 f"seed {r['bootstrap']['seed']}, {r['bootstrap']['resamples']} resamples)" if r['weighted_per_success_ci95']
                 else ' (no interval: tasks share calls)' if r['weighted_per_success'] is not None and r['overlapping_tasks']
                 else ' (no interval: fewer than 2 joined tasks or undefined)' if r['weighted_per_success'] is not None else '')]
    lines.append(f"weighted per quality point: {r['weighted_per_quality_point_text']}" + (
        f" over {r['scored_tasks']} scored tasks of {r['joined']} joined" if r['weighted_per_quality_point'] is not None
        else f" ({r['scored_tasks']} scored of {r['joined']} joined)") + (
        f" (bootstrap 95% {r['weighted_per_quality_point_ci95'][0]:,}-{r['weighted_per_quality_point_ci95'][1]:,})"
        if r['weighted_per_quality_point_ci95'] else ''))
    if r['score_out_of_range']:
        lines.append(f"{r['score_out_of_range']} promptfoo scores outside [0, 1] left out (not clamped)")
    if any(r['ignored_fields'].values()):
        lines.append('invalid optional fields ignored (left unset): ' + ', '.join(f'{k} {v}' for k, v in r['ignored_fields'].items() if v))
    for k, what in (('duplicates_ignored', 'duplicate ids in the store (last line kept)'),
                    ('unreadable_lines', 'unreadable store lines skipped (torn writes)'),
                    ('future_recorded_at', 'rows recorded in the future (left out of --since)')):
        if r.get(k):
            lines.append(f'{r[k]} {what}')
    if r['small_sample']:
        lines.append(f"WARNING small sample: {r['joined']} joined tasks < {r['min_reliable_n']} (rule of thumb, not a test); "
                     'read intervals and ratios as indicative')
    if r['partially_unknown'] or r['overlapping_tasks']:
        lines.append(f"{r['partially_unknown']} joined tasks include calls with unknown usage (left out); "
                     f"{r['overlapping_tasks']} tasks share calls with another task (each call counted once in the total)")
    lines += [f"unjoined: {u['id']} ({u['reason']})" for u in r['unjoined_tasks']]
    if r.get('group_by'):
        g = r['group_by']
        lines.append(f"grouped by {g['by']}" + (f" (task goes to 'mixed' if no {g['by']} has >= {g['mixed_share_threshold']:.0%} of its known weighted units)"
                                              if g['mixed_share_threshold'] else ''))
        for b in g['groups']:
            ci, qci = b['weighted_per_success_ci95'], b['weighted_per_quality_point_ci95']
            lines.append(f"  {b['group']}: tasks {b['tasks']}, joined {b['joined']}, unjoined {b['unjoined']}, unknown usage {b['unknown_usage']}, successes {b['successes']}"
                         f" (joined {b['joined_successes']}), pass {b['pass_rate']:.1%} "
                         f"(Wilson {b['pass_rate_wilson95'][0]:.1%}-{b['pass_rate_wilson95'][1]:.1%}); "
                         f"per success {b['weighted_per_success_text']} (n={b['joined_successes']}"
                         + (f', 95% {ci[0]:,}-{ci[1]:,}' if ci else '') + f"); per quality point {b['weighted_per_quality_point_text']}"
                         f" (n={b['scored_tasks']} scored" + (f', 95% {qci[0]:,}-{qci[1]:,}' if qci else '') + ')'
                         + (' [small sample]' if b['small_sample'] and b['group'] not in ('unjoined', 'unknown usage') else ''))
    if base:
        ci = base['ci95']
        lines.append(f"vs baseline over {base['paired_tasks']} paired tasks: {base['difference_text']} weighted per success"
                     + (f' (bootstrap 95% {ci[0]:,}-{ci[1]:,})' if ci else f" ({base['ci_note']})" if base.get('ci_note')
                        else '') + '; ' + base['note'])
    return '\n'.join(lines)


def _store_lines(path):
    try:
        return _read_text(path, 'utf-8').splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        raise StoreError(f'cannot read the store ({type(e).__name__})') from None


def _is_json(line):
    try:
        _loads(line)
    except ValueError:
        return False
    return True


def _line_id(line):
    try:
        o = _loads(line)
    except ValueError:
        return None
    return o.get('id') if isinstance(o, dict) else None


def _try_lock(fd):
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd):
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _locked(path):
    """Advisory lock on <store>.lock around check + write; gives up (StoreError) after LOCK_WAIT seconds."""
    lock = os.fspath(path) + '.lock'
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise StoreError(f'store is locked by another writer ({lock}); gave up after {LOCK_WAIT:g} s') from None
                time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _prepare(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except (FileExistsError, NotADirectoryError):
        raise StoreError(f'{path.parent} exists and is not a directory') from None


def id_recorded(home, id_):
    return any(_line_id(x) == id_ for x in _store_lines(store_path(home)))


def record_outcome(home, id_, passed, score=None, kind=None, labels=None, session=None, start=None, end=None, replace=False):
    """Append (or with `replace`, swap) one outcome in the store. ValueError = invalid input, FileExistsError = duplicate id."""
    if not identifier(id_):
        raise ValueError('id must be an identifier (letters, digits, _.:/@+-; no free text)')
    score, kind, labels = _extras(score, kind, labels)
    if session is not None and (start is not None or end is not None):
        raise ValueError('use --session or --start/--end, not both')
    if session is not None and not identifier(session):
        raise ValueError('session must be an identifier')
    o = dict(id=id_, passed=passed)
    if session is not None:
        o['session_id'] = session
    if (start is None) != (end is None):
        raise ValueError('--start and --end go together')
    if start is not None:
        try:
            o['started_at'], o['ended_at'] = _ts(start), _ts(end)
        except ValueError:
            raise ValueError('bad --start/--end (epoch seconds or ISO-8601)') from None
        if o['ended_at'] < o['started_at']:
            raise ValueError('--end is before --start')
    for k, v in (('score', score), ('kind', kind), ('labels', labels)):
        if v is not None:
            o[k] = v
    o['recorded_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    line = json.dumps(o, separators=(',', ':'))
    path = store_path(home)
    _prepare(path)
    with _locked(path):
        keep = _store_lines(path)
        if any(_line_id(x) == id_ for x in keep):
            if not replace:
                raise FileExistsError(id_)
            export.write_atomic(path, '\n'.join([x for x in keep if x.strip() and _is_json(x) and _line_id(x) != id_]
                                                 + [line]) + '\n', force=True)  # torn lines dropped
            return o
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            data = (line + '\n').encode('utf-8')
            if os.fstat(fd).st_size:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b'\n':  # torn last line: do not glue ours onto it
                    data = b'\n' + data
            os.write(fd, data)
        finally:
            os.close(fd)
    return o


def _labels(pairs):
    out = {}
    for p in pairs or ():
        k, sep, v = p.partition('=')
        if not sep:
            raise ValueError(f'label {p!r}: expected KEY=VALUE')
        if k in out:
            raise ValueError(f'label {k!r} given more than once')
        out[k] = v
    return out


def run_outcome(args):
    """`tokenscope outcome record|run`: the only writes are to <home>/tokenscope/outcomes.jsonl (+ its .lock).
    `run` returns the child's exit code verbatim (a signal -N becomes 128+N, Ctrl-C 130); its own pre-launch errors
    print 'tokenscope outcome:' on stderr."""
    home = sources.hermes_home(args.home)
    rec = dict(kind=args.kind, session=args.session, replace=args.replace)
    try:
        rec['labels'] = _labels(args.label) or None
        if args.outcome == 'record':
            rec.update(score=args.score, start=args.start, end=args.end)
            if args.score is not None:
                try:
                    rec['score'] = float(args.score)
                except ValueError:
                    raise ValueError('score must be a finite number in [0, 1]') from None
            o = record_outcome(home, args.id, args.passed, **rec)
            print(f"recorded {o['id']}: {'passed' if o['passed'] else 'failed'}")
            return 0
        cmd = args.cmd[1:] if args.cmd[:1] == ['--'] else args.cmd
        if not cmd:
            raise ValueError('no command given: tokenscope outcome run [options] -- CMD [ARGS...]')
        id_ = args.id or f"run-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
        _extras(None, rec['kind'], rec['labels'])  # fail before running anything
        if not identifier(id_) or (args.session and not identifier(args.session)):
            raise ValueError('id and session must be identifiers')
        exe = shutil.which(cmd[0])
        if exe and _is_windows() and exe.lower().endswith(('.bat', '.cmd')):
            raise ValueError(f'{cmd[0]} resolves to a batch file, which cmd.exe would parse (argument injection); '
                             f'refused. Run it explicitly: tokenscope outcome run -- cmd /c {cmd[0]} ...')
        if not args.replace and id_recorded(home, id_):
            raise FileExistsError(id_)  # before the command runs, not after
    except ValueError as e:
        print(f'tokenscope outcome: {e}', file=sys.stderr)
        return 3
    except FileExistsError:
        print(f'tokenscope outcome: id {args.id or id_!r} already recorded; use --replace to overwrite it', file=sys.stderr)
        return 2
    except OSError as e:
        print(f'tokenscope outcome: cannot write the store ({type(e).__name__}: {e})', file=sys.stderr)
        return 3
    start = time.time()
    if exe is None:
        print(f'tokenscope outcome: command not found: {cmd[0]}', file=sys.stderr)
        code = 127
    else:
        try:
            code = subprocess.call([exe, *cmd[1:]], env=child_env())
            if code < 0:  # POSIX: killed by signal -code
                code = 128 - code
        except KeyboardInterrupt:
            code = 130
        except OSError as e:
            print(f'tokenscope outcome: cannot run {cmd[0]}: {type(e).__name__}', file=sys.stderr)
            code = 126
    try:
        win = {} if args.session else dict(start=start, end=time.time())
        record_outcome(home, id_, code == 0, **win, **rec)
    except (ValueError, FileExistsError, OSError) as e:  # the command's own exit code still wins
        print(f'tokenscope outcome: result not recorded ({type(e).__name__}: {e})', file=sys.stderr)
    return code


def run(args):
    home = sources.hermes_home(args.home)
    try:
        if args.since is not None and args.results:
            raise InputError('--since filters the outcome store; it cannot be combined with --results')
        tasks, stats = (load_tasks(args.results, args.format), {}) if args.results else load_store(home, args.since)
        base_tasks = load_tasks(args.baseline, args.format) if args.baseline else None
    except InputError as e:
        print(f'tokenscope outcomes: {e}', file=sys.stderr)
        return 3
    mult = sources.load_config(home).get('multipliers') or {}
    rows, meta = sources.load_requests(home), sources.load_sessions(home)  # all profiles: delegation crosses them
    cur = join(tasks, rows, meta, mult, args.profile)
    data = dict(report(cur, args.seed, args.resamples), **stats)
    if base_tasks:
        data['baseline'] = paired(join(base_tasks, rows, meta, mult, args.profile), cur, args.seed, args.resamples)
    if args.group_by:
        data['group_by'] = grouped(cur, args.group_by, args.seed, args.resamples)
    print(json.dumps(data, indent=2) if args.json else render(data, data.get('baseline')))
    return 0
