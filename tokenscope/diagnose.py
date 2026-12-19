"""Read-side diagnostics over a ledger: weighted proxy, context growth, cache rebuilds. No ledger schema change."""

import hashlib
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from .core import reader

DEFAULT_WEIGHTS = {'uncached': 1.0, 'cache_read': 0.1, 'cache_write': 1.25, 'output': 5.0}
THRESHOLDS = (150_000, 200_000, 300_000)
GAP_BUCKETS = (('<=5min', 300), ('5-60min', 3600), ('>1h', None))
LABEL = 'proxy, not billing'
TTL_1H_WEIGHT = 2.0  # a 1h cache write costs 2x base input (a 5m one, DEFAULT_WEIGHTS['cache_write'], 1.25x); opt-in


def state_sessions(state_db):
    """(models, parents, status) from Hermes state.db, read-only. Fails soft; status is ok/unavailable.

    Hermes compression ends a session and continues in a child row linked by parent_session_id, so the
    ledger's compression call and later main calls can carry different session ids.
    """
    models, parents = {}, {}
    status = 'unavailable'
    try:
        path = Path(state_db).resolve()
        if not path.exists():
            return models, parents, status
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('SELECT 1 FROM sessions LIMIT 1')
            status = 'ok'
            try:
                models = {sid: model for sid, model in db.execute('SELECT id, model FROM sessions') if model}
            except sqlite3.Error:  # old schema without model
                pass
            try:
                parents = {sid: p for sid, p in db.execute(
                    'SELECT id, parent_session_id FROM sessions WHERE parent_session_id IS NOT NULL')}
            except sqlite3.Error:
                pass
    except (OSError, sqlite3.Error):
        status = 'unavailable'
    return models, parents, status


def state_models(state_db):
    return state_sessions(state_db)[0]


def _root(sid, parents):
    seen = set()
    while sid in parents and sid not in seen:
        seen.add(sid)
        sid = parents[sid]
    return sid


def _multiplier(model, multipliers):
    """Longest matching substring key wins, so 'opus-5' beats 'opus' regardless of dict order."""
    hits = [(len(k), m) for k, m in (multipliers or {}).items() if model and k in model]
    return max(hits, key=lambda h: h[0])[1] if hits else 1.0


def usage_known(row):
    """The one rule for known usage: input AND output tokens were reported. Cache fields may be NULL; they then add
    no cache-read/write share. A row failing this has unknown weighted units (None), never 0."""
    return row.get('input_tokens') is not None and row.get('output_tokens') is not None


def weighted(row, weights, mult=1.0, ttl_split=False):
    """Weighted units per bucket. Cache writes are one flat weight unless ``ttl_split`` is set and the row's 5m/1h split
    is known: then the 1h part weighs TTL_1H_WEIGHT. A row with an unknown split stays flat either way."""
    n = lambda k: row[k] or 0
    read, write = n('cached_input_tokens'), n('cache_write_tokens')
    parts = {'uncached': max(n('input_tokens') - read - write, 0), 'cache_read': read,
             'cache_write': write, 'output': n('output_tokens')}
    out = {k: v * weights[k] * mult for k, v in parts.items()}
    if ttl_split:
        five, hour = row.get('cache_write_5m_tokens'), row.get('cache_write_1h_tokens')
        if five is not None and hour is not None:
            out['cache_write'] = (five * weights['cache_write'] + hour * weights.get('cache_write_1h', TTL_1H_WEIGHT)) * mult
    return out


def _bucket(gap):
    if gap is None:
        return 'unknown'
    return next(name for name, hi in GAP_BUCKETS if hi is None or gap <= hi)


def _sid(session_id):
    """Pseudonymous label (8-char sha256 prefix): stable and low-collision, not anonymous."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:8]


def diagnose(db_path, state_db=None, weights=None, multipliers=None, cap=200_000, rebuild_min=30_000, ttl_split=False):
    weights = {**DEFAULT_WEIGHTS, **({'cache_write_1h': TTL_1H_WEIGHT} if ttl_split else {}), **(weights or {})}
    models, parents, state_status = state_sessions(state_db) if state_db else ({}, {}, None)
    with reader(db_path) as db:
        if db is None:
            return {'ledger': 'not_initialized'}
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM requests WHERE outcome = 'success' ORDER BY started_at")]
    resolved = 0
    for r in rows:
        if r['model'] is None and r['session_id'] in models:
            r['model'], resolved = models[r['session_id']], resolved + 1
    by_model, total = defaultdict(lambda: defaultdict(float)), defaultdict(float)
    writers = [r for r in rows if r['cache_write_tokens']]  # rows where the 5m/1h split matters
    known = sum(r['cache_write_5m_tokens'] is not None and r['cache_write_1h_tokens'] is not None for r in writers)
    for r in rows:
        name = r['model'] or 'unknown'
        for k, v in weighted(r, weights, _multiplier(r['model'], multipliers), ttl_split).items():
            by_model[name][k] += v
            total[k] += v
        by_model[name]['raw_input_tokens'] += r['input_tokens'] or 0
        by_model[name]['raw_output_tokens'] += r['output_tokens'] or 0
    grand = sum(total.values()) or 1
    for r in rows:
        r['session_id'] = _root(r['session_id'], parents) if r['session_id'] else None
    compressions = defaultdict(int)
    sessions = defaultdict(list)
    for r in rows:
        if r['kind'] == 'auxiliary' and r['aux_task'] == 'compression' and r['session_id']:
            compressions[r['session_id']] += 1
        elif r['kind'] == 'main' and r['session_id']:
            sessions[r['session_id']].append(r)
    for calls in sessions.values():  # re-rooting interleaves parent/child calls
        calls.sort(key=lambda c: (c['started_at'] or 0, c['ended_at'] or 0))
    report_sessions = []
    rebuilds = {name: {'calls': 0, 'write_tokens': 0} for name in [b[0] for b in GAP_BUCKETS] + ['unknown']}
    calls_over = dict.fromkeys(THRESHOLDS, 0)
    for sid, calls in sessions.items():
        ctx = [c['input_tokens'] or 0 for c in calls]
        peak = max(ctx)
        over = {t: sum(x > t for x in ctx) for t in THRESHOLDS}
        for t in THRESHOLDS:
            calls_over[t] += over[t]
        for a, b in zip(calls, calls[1:]):
            if (b['cache_write_tokens'] or 0) >= rebuild_min:
                gap = None
                if a['ended_at'] is not None and b['started_at'] is not None:
                    gap = b['started_at'] - a['ended_at']  # ledger timestamps are epoch seconds
                    gap = gap if gap >= 0 else None
                bucket = rebuilds[_bucket(gap)]
                bucket['calls'] += 1
                bucket['write_tokens'] += b['cache_write_tokens']
        report_sessions.append({
            'session': _sid(sid), 'calls': len(calls), 'first_context': ctx[0], 'peak_context': peak,
            'growth_factor': round(peak / ctx[0], 2) if ctx[0] else None,
            **{f'calls_over_{t // 1000}k': n for t, n in over.items()},
            'compression_events': compressions[sid],
            'flag_no_compression_over_cap': peak > cap and not compressions[sid]})
    report_sessions.sort(key=lambda s: -s['peak_context'])
    return {
        'weighted_units': {'label': LABEL, 'weights': weights, 'model_multipliers': multipliers or {},
                           **({'cache_write_ttl_split': {
                               '1h_weight': weights['cache_write_1h'], 'rows_with_cache_writes': len(writers),
                               'rows_split_known': known, 'rows_flat': len(writers) - known}} if ttl_split else {}),
                           'total': round(sum(total.values())),
                           'share': {k: round(v / grand, 3) for k, v in total.items()},
                           'by_model': {m: {k: round(v) for k, v in d.items()} for m, d in by_model.items()}},
        'model_resolved_from_state_db': resolved,
        **({'state_db': state_status} if state_db else {}),
        'context': {'cap': cap, 'sessions': len(report_sessions), 'compression_events': sum(compressions.values()),
                    'calls_over': {f'{t // 1000}k': n for t, n in calls_over.items()},
                    'flagged_sessions': sum(s['flag_no_compression_over_cap'] for s in report_sessions),
                    'top_sessions': report_sessions[:10]},
        'cache_rebuilds': {'min_write_tokens': rebuild_min, 'by_idle_gap': rebuilds},
    }
