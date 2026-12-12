"""`tokenscope latency`: time to first chunk, output throughput and total duration of main calls, per model, provider
or profile, with the weighted cost per call beside them. Read-only.

What the numbers can and cannot separate (docs/latency.md): `first_chunk_at` is stamped by Hermes on the client when the
first stream chunk arrives, so time to first chunk (TTFC) = network + provider queueing + prefill, not separable from
here. Hermes stamps `started_at` once before its retry loop, so a retried call's TTFC includes the failed attempts:
a success whose request id also has a failed attempt in the ledger (`api_request_error`, same session) is reported
apart and never mixed into the clean figures. `post_api_request` itself carries no retry count. Unknown is not zero: calls without timing are counted
by reason and left out."""

import math
from collections import defaultdict

from .attrib import weighted_or_none
from .breakdown import _model
from .diagnose import DEFAULT_WEIGHTS, LABEL

MIN_RELIABLE_N = 30  # rule of thumb for the small-sample flag, not a statistical test
MIN_GEN_S = 0.2  # a shorter stream gives a throughput dominated by timer and chunking noise
SLACK_S = 0.001  # clock rounding between Hermes' started_at, first_chunk_at and ended_at
PROMPT_BUCKETS = ((8_000, '<8K'), (32_000, '8K-32K'), (128_000, '32K-128K'), (math.inf, '>=128K'))
WARM_SHARE = 0.5  # cache-read share of the prompt at or above which a call counts as warm
GROUPS = ('model', 'provider', 'profile')


def _pct(xs, p):
    """Nearest-rank percentile of a sorted list (as `models` uses), or None."""
    return round(xs[max(math.ceil(p * len(xs)) - 1, 0)], 3) if xs else None


def median_ci(xs):
    """Distribution-free 95% interval for the median of sorted xs from order statistics (binomial, p=0.5); exact up to
    n=1000, normal approximation above. None below n=6, where no pair of order statistics reaches 95%."""
    n = len(xs)
    if n < 6:
        return None
    if n <= 1000:
        total, cum, j = 2 ** n, 0, 0
        while (cum + math.comb(n, j)) * 40 <= total:  # P(Bin(n, 1/2) <= j) <= 0.025
            cum += math.comb(n, j)
            j += 1
        # cum = P(X <= j-1) <= 0.025, so [x(j), x(n-j+1)] (1-based) covers the median with >= 95%
        lo = max(j, 1)
    else:
        lo = max(int(math.floor(n / 2 - 1.959963984540054 * math.sqrt(n) / 2)), 1)
    return [round(xs[lo - 1], 3), round(xs[n - lo], 3)]


def classify(r, retried=False):
    """(status, ttfc_s, generation_s) of one successful main call. status: ok | retried | not_recorded |
    not_streamed | invalid. `retried`: the same request id has a failed attempt (or the row carries a retry count)."""
    if not r.get('timed'):
        return 'not_recorded', None, None
    first, start, end = r.get('first_chunk_at'), r['started_at'], r.get('ended_at')
    if first is None:
        return 'not_streamed', None, None
    if first < start - SLACK_S or (end is not None and first > end + SLACK_S):
        return 'invalid', None, None
    ttfc, gen = max(first - start, 0.0), None if end is None else max(end - first, 0.0)
    return ('retried' if retried or r.get('retry_count') else 'ok'), ttfc, gen


def _bucket(r):
    p = r.get('input_tokens')
    if p is None:
        return 'unknown', 'unknown'
    size = next(name for top, name in PROMPT_BUCKETS if p < top)
    read = r.get('cached_input_tokens')
    cache = 'unknown' if read is None or not p else 'warm' if read / p >= WARM_SHARE else 'cold'
    return size, cache


def _dist(xs, low=False):
    xs = sorted(xs)
    out = dict(n=len(xs), p50=_pct(xs, 0.5), p50_ci95=median_ci(xs), p90=_pct(xs, 0.9), p95=_pct(xs, 0.95))
    if low:  # throughput: the slow tail is the low percentile
        out = dict(n=len(xs), p50=_pct(xs, 0.5), p50_ci95=median_ci(xs), p10=_pct(xs, 0.1))
    return out


def _group(rs, meta, mult, failed_ids):
    ok, retried, status = [], [], defaultdict(int)
    failed = dict(attempts=0, rate_limited=0, server_error=0, other=0)
    tps, too_short, out_unknown, durations, weights, w_unknown = [], 0, 0, [], [], 0
    by_prompt = defaultdict(list)
    for r in rs:
        if r['outcome'] == 'failed':  # one row per failed attempt; a 429 or 5xx is provider-side pressure
            code = r.get('status_code')
            failed['attempts'] += 1
            failed['rate_limited' if code == 429 else 'server_error' if code and code >= 500 else 'other'] += 1
            continue
        if r['outcome'] != 'success':
            continue
        st, ttfc, gen = classify(r, r.get('request_id') is not None and (r.get('session_id'), r['request_id']) in failed_ids)
        status[st] += 1
        if st != 'retried' and r.get('ended_at') is not None and r['ended_at'] >= r['started_at']:
            durations.append(r['ended_at'] - r['started_at'])  # a retried call's start predates its failed attempts
        w = weighted_or_none(r, DEFAULT_WEIGHTS, mult, meta)
        if w is None:
            w_unknown += 1
        else:
            weights.append(w)
        if st == 'retried':
            retried.append(ttfc)
        if st != 'ok':
            continue
        ok.append(ttfc)
        by_prompt[_bucket(r)].append(ttfc)
        out = r.get('output_tokens')
        if out is None:
            out_unknown += 1
        elif gen is None or gen < MIN_GEN_S or not out:
            too_short += 1
        else:
            tps.append(out / gen)
    calls = sum(status.values())
    ttfc_d = _dist(ok)
    return dict(calls=calls, timing=dict(ok=status['ok'], retried=status['retried'],
                                         not_recorded=status['not_recorded'], not_streamed=status['not_streamed'],
                                         invalid=status['invalid']),
                ttfc_s=ttfc_d, small_sample=ttfc_d['n'] < MIN_RELIABLE_N,
                retried_ttfc_s=dict(n=len(retried), p50=_pct(sorted(retried), 0.5)),
                output_tokens_per_s=dict(**_dist(tps, low=True), output_unknown=out_unknown, too_short=too_short),
                duration_s=dict(n=len(durations), p50=_pct(sorted(durations), 0.5), p95=_pct(sorted(durations), 0.95)),
                weighted_per_call=round(sum(weights) / len(weights), 1) if weights else None,
                weighted_unknown_calls=w_unknown, failed_attempts=failed,
                ttfc_by_prompt=[dict(prompt=k[0], cache=k[1], n=len(v), p50=_pct(sorted(v), 0.5))
                                for k, v in sorted(by_prompt.items(), key=lambda kv: _order(kv[0]))])


def _order(key):
    sizes = [name for _, name in PROMPT_BUCKETS] + ['unknown']
    return sizes.index(key[0]), ('cold', 'warm', 'unknown').index(key[1])


def report(rows, meta, by='model', multipliers=None, days=None):
    """rows: sources.load_latency_rows output (main calls)."""
    if by not in GROUPS:
        raise ValueError(f'by must be one of {GROUPS}')
    failed_ids = {(r.get('session_id'), r['request_id']) for r in rows
                  if r['outcome'] == 'failed' and r.get('request_id') is not None}
    groups = defaultdict(list)
    for r in rows:
        key = _model(r, meta) if by == 'model' else (r.get(by) or 'unknown')
        groups[key].append(r)
    out = [dict(group=k, **_group(rs, meta, multipliers, failed_ids)) for k, rs in groups.items()]
    out.sort(key=lambda g: (-g['calls'], g['group']))
    total = _group(rows, meta, multipliers, failed_ids)
    return dict(label=LABEL, by=by, days=days, groups=out, total=total,
                thresholds=dict(min_reliable_n=MIN_RELIABLE_N, min_generation_s=MIN_GEN_S, warm_cache_share=WARM_SHARE),
                notes=['time to first chunk = network + provider queueing + prefill, measured on the client; not '
                       'separable here',
                       'a call with a failed attempt under the same request id carries the first attempt\'s start, so it is '
                       'reported apart',
                       'output tokens/s = output tokens / (end - first chunk); includes reasoning and tool-call tokens',
                       'calls without timing are counted by reason and left out, never 0',
                       'weighted units are a proxy, not money'])


def _s(v):
    return 'n/a' if v is None else f'{v:.2f}s' if v < 100 else f'{v:,.0f}s'


def _ci(c):
    return '' if not c else f' (95% {c[0]:.2f}-{c[1]:.2f})'


def render(d):
    t = d['total']['timing']
    lines = [f"latency ({d['label']}): main calls by {d['by']}"
             + (f", last {d['days']:g} days" if d['days'] else '') + '; time to first chunk (TTFC) = network + queue + '
             'prefill, client-side',
             f"timing: {t['ok']} ok, {t['retried']} retried (apart), {t['not_streamed']} not streamed, "
             f"{t['not_recorded']} not recorded (before 0.6 or no first_chunk_at), {t['invalid']} invalid"]
    for g in d['groups']:
        f, tp, fa = g['ttfc_s'], g['output_tokens_per_s'], g['failed_attempts']
        ttfc = ('TTFC no timing' if not f['n'] else
                f"TTFC p50 {_s(f['p50'])}{_ci(f['p50_ci95'])} p95 {_s(f['p95'])} (n {f['n']}"
                f"{', small sample' if g['small_sample'] else ''})  out/s p50 "
                f"{'n/a' if tp['p50'] is None else format(tp['p50'], ',.0f')} p10 "
                f"{'n/a' if tp['p10'] is None else format(tp['p10'], ',.0f')} (n {tp['n']})")
        lines.append(f"{g['group']:<34} calls {g['calls']:>5}  {ttfc}  total p50 "
                     f"{_s(g['duration_s']['p50'])}  weighted/call "
                     f"{'unknown' if g['weighted_per_call'] is None else format(g['weighted_per_call'], ',.0f')} "
                     f"(n {g['calls'] - g['weighted_unknown_calls']})"
                     + (f"  failed attempts {fa['attempts']} (429 {fa['rate_limited']}, 5xx {fa['server_error']})"
                        if fa['attempts'] else ''))
        cells = [f"{b['prompt']}/{b['cache']} {_s(b['p50'])} (n {b['n']})" for b in g['ttfc_by_prompt']]
        if cells:
            lines.append('    TTFC p50 by prompt/cache: ' + ', '.join(cells))
    if not d['groups']:
        lines.append('no main calls in the window')
    elif not t['ok'] + t['retried'] + t['not_streamed'] + t['invalid']:
        lines.append('no stream timing recorded yet: TokenScope 0.6+ records it from new calls (Hermes first_chunk_at)')
    return '\n'.join(lines + d['notes'][:1])
