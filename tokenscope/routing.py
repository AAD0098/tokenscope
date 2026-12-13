"""`tokenscope route simulate POLICY`: replay recorded traffic through a routing policy offline. An ESTIMATE in weighted
proxy units, not money; nothing here calls a model, routes a request or changes any setting.

A policy may only use what a router knows BEFORE it sends the request (call kind, auxiliary task, profile, recorded
model, prompt size, position in the session). Anything that is only known afterwards (output size, duration, errors,
the outcome) is refused, because a policy that peeks at it would look better here than it could ever be live.

Cost: each re-routed row is priced at the target's configured multiplier on its recorded tokens, inside a sensitivity
band on token volume. A call on a model the session was not on just before cannot read that model's prompt cache, so its
cache reads are charged as writes (switch penalty, on by default, pessimistic): a main call that moves, a session's first
call that moves, a call that returns to its recorded model after a moved call, and a moved auxiliary call. A change of
model that was already in the recording is not charged. A prompt size the ledger did not record matches no size rule.
Quality: never simulated. The report shows, beside the cost, what the recorded outcomes say about each target model."""

import json
import re
import sqlite3
import sys
import time
from collections import defaultdict

from . import outcomes, sources
from .core import identifier
from .counterfactual import DEFAULT_BAND, InputError, _in, _p, _rate, _wilson, parse_band, price_factor, units
from .diagnose import usage_known

SCHEMA = 'tokenscope.route.v1'
LABEL = 'SIMULATION, bounded by stated assumptions; weighted proxy units, not money; quality NOT simulated'
MAX_POLICY_BYTES = 1 << 20
MAX_RULES = 100
KINDS = ('main', 'auxiliary')
LIST_KEYS = ('aux_task', 'profile', 'model')
NUM_KEYS = ('input_tokens_lt', 'input_tokens_gte', 'call_index_lt', 'call_index_gte')
ALLOWED_WHEN = ('kind',) + LIST_KEYS + NUM_KEYS
HINDSIGHT = re.compile(r'output|reason|duration|latency|elapsed|ended|outcome|error|status|finish|retry|cache|cost|weighted|pass|score|quality', re.I)
CAVEATS = (
    'quality is not simulated: the quality block shows only recorded outcomes on each target model, which ran different tasks',
    'the penalty applies to a call that moves, to a call that returns to its recorded model after a moved one, and to a moved auxiliary call; a cache still warm on the new model is ignored',
    'call_index counts successful main calls from the start of the recorded session; calls without a session id count as index 0',
    'a row whose recorded model is already the routed model is left as recorded',
)


class PolicyError(InputError):
    pass


def _ident(v, what):
    if not isinstance(v, str) or not identifier(v):
        raise PolicyError(f'{what} must be a plain identifier string')
    return v


def _names(v, what):
    v = [v] if isinstance(v, str) else v
    if not isinstance(v, list) or not v or len(v) > 32:
        raise PolicyError(f'{what} must be a string or a list of 1-32 strings')
    return tuple(_ident(x, what) for x in v)


def _when(w, where):
    if not isinstance(w, dict) or not w:
        raise PolicyError(f'{where}: "when" must be a non-empty object')
    out = {}
    for k, v in w.items():
        if k not in ALLOWED_WHEN:
            hint = ' (not known before the call is sent; a router cannot use it)' if HINDSIGHT.search(str(k)) else ''
            raise PolicyError(f'{where}: unknown condition {k!r}{hint}; allowed: {", ".join(ALLOWED_WHEN)}')
        if k == 'kind':
            if v not in KINDS:
                raise PolicyError(f'{where}: kind must be main or auxiliary')
            out[k] = v
        elif k in LIST_KEYS:
            out[k] = _names(v, f'{where}: {k}')
        else:
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise PolicyError(f'{where}: {k} must be an integer >= 0')
            out[k] = v
    if ('call_index_lt' in out or 'call_index_gte' in out) and out.get('kind') != 'main':
        raise PolicyError(f'{where}: call_index needs "kind": "main"')
    return out


def parse_policy(data):
    if not isinstance(data, dict):
        raise PolicyError('policy must be a JSON object')
    extra = set(data) - {'name', 'default', 'rules'}
    if extra:
        raise PolicyError(f'unknown policy keys: {sorted(extra)}')
    rules = data.get('rules')
    if not isinstance(rules, list) or not rules or len(rules) > MAX_RULES:
        raise PolicyError(f'"rules" must be a list of 1-{MAX_RULES} rules')
    out, seen = [], set()
    for i, r in enumerate(rules, 1):
        where = f'rule {i}'
        if not isinstance(r, dict) or set(r) - {'id', 'when', 'route_to'} or 'when' not in r or 'route_to' not in r:
            raise PolicyError(f'{where}: expected an object with "when" and "route_to" (and optionally "id")')
        rid = _ident(r.get('id', f'rule{i}'), f'{where}: id')
        if rid in seen or rid == 'default':
            raise PolicyError(f'{where}: duplicate or reserved id {rid!r}')
        seen.add(rid)
        out.append(dict(id=rid, when=_when(r['when'], where), route_to=_ident(r['route_to'], f'{where}: route_to')))
    default = data.get('default')
    return dict(name=_ident(data.get('name', 'policy'), 'name'), rules=out,
                default=None if default is None else _ident(default, 'default'))


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise PolicyError(f'duplicate key {next(k for k in keys if keys.count(k) > 1)!r}: the last one would silently win')
    return dict(pairs)


def _no_constant(name):
    raise PolicyError(f'{name} is not valid in a policy')


def load_policy(path):
    try:
        with open(path, 'rb') as f:
            raw = f.read(MAX_POLICY_BYTES + 1)
        if len(raw) > MAX_POLICY_BYTES:
            raise PolicyError(f'{path} is larger than {MAX_POLICY_BYTES} bytes')
        return parse_policy(json.loads(raw.decode('utf-8'), object_pairs_hook=_no_duplicates, parse_constant=_no_constant))
    except OSError as e:
        raise PolicyError(f'cannot read {path}: {e.strerror or e}') from None
    except (ValueError, RecursionError) as e:
        if isinstance(e, PolicyError):
            raise
        raise PolicyError(f'{path} is not valid JSON: {e}') from None


def _matches(when, row, model, index):
    if 'kind' in when and row['kind'] != when['kind']:
        return False
    if 'aux_task' in when and row.get('aux_task') not in when['aux_task']:
        return False
    if 'profile' in when and row['profile'] not in when['profile']:
        return False
    if 'model' in when and not (model and any(m in model for m in when['model'])):
        return False
    size = row.get('input_tokens')
    if 'input_tokens_lt' in when and not (size is not None and size < when['input_tokens_lt']):
        return False  # a prompt size the ledger did not record matches no size condition
    if 'input_tokens_gte' in when and not (size is not None and size >= when['input_tokens_gte']):
        return False
    for k, ok in (('call_index_lt', lambda i, x: i < x), ('call_index_gte', lambda i, x: i >= x)):
        if k in when and (index is None or not ok(index, when[k])):
            return False
    return True


def _same(a, b):
    return bool(a and b and (a in b or b in a))


def simulate(rows, meta, multipliers, policy, since=None, band=DEFAULT_BAND, switch_penalty=True):
    """rows: every successful ledger row (call_index needs each session from its first call); `since` limits which are priced."""
    targets = sorted({r['route_to'] for r in policy['rules']} | ({policy['default']} if policy['default'] else set()))
    for t in targets:
        f = price_factor(t, multipliers)
        if f is None or f <= 0:
            raise PolicyError(f'no multiplier configured for {t!r}: cannot price it (pass --multipliers \'{{"{t}": <factor>}}\' or set it in limits.json)')
    factor = {t: price_factor(t, multipliers) for t in targets}
    rows = sorted(rows, key=lambda r: (r['started_at'] or 0, r['event_id']))
    last, count = {}, defaultdict(int)  # session -> (previous simulated model, was it moved, its recorded model) / main calls so far
    per, left_out, assumed, assumed_moved, priced, back = {}, 0, 0, 0, 0, 0
    totals = dict(actual=0.0, sim=[0.0, 0.0, 0.0], penalty=0.0)
    by_model = defaultdict(lambda: dict(calls=0, prompt_tokens=0, actual=0.0))
    lo, hi = band
    since_ts = since if since is not None else float('-inf')
    for r in rows:
        main = r['kind'] == 'main'
        sid = r.get('session_id')
        model = (r.get('model') or (meta.get(sid) or {}).get('model')) if sid else r.get('model')
        index = None
        if main:
            index = count[sid] if sid else 0
            if sid:
                count[sid] += 1
        # The routing decision uses only what a router knows before sending, so it does not wait for usage to be recorded
        rule = next((x for x in policy['rules'] if _matches(x['when'], r, model, index)), None)
        target = rule['route_to'] if rule else policy['default']
        rid = rule['id'] if rule else 'default'
        moves = target is not None and not _same(target, model)
        effective = target if moves else model
        if main and sid:  # state follows every earlier call, in the window or not; None = first call of the session
            prev, prev_moved, prev_rec = last.get(sid, (None, False, None))
            last[sid] = (effective, moves, model)
            # a call on a model the session was not on just before cannot read that model's cache: moving away, and moving
            # back to the model a moved call left. A model change that is already in the recording is not charged.
            cold = switch_penalty and ((prev is None and moves) or (prev is not None and not _same(prev, effective) and (moves or (prev_moved and _same(prev_rec, model)))))
        else:  # auxiliary or sessionless: nothing carries over, so a moved call starts cold
            cold = switch_penalty and moves
        if (r['started_at'] or 0) < since_ts:
            continue
        if not usage_known(r):
            left_out += 1
            continue
        f_act = price_factor(model, multipliers)
        if f_act is None:
            f_act, assumed = 1.0, assumed + 1
        actual = units(r, f_act)
        priced += 1
        totals['actual'] += actual
        if not moves:
            delta = units(r, f_act, 1.0, True) - actual if cold else 0.0
            for i in range(3):
                totals['sim'][i] += actual + delta
            totals['penalty'] += delta
            back += delta > 0
            continue
        raw, plain = units(r, factor[target], 1.0, cold), units(r, factor[target])
        p = per.setdefault(rid, dict(rule=rid, route_to=target, calls=0, actual=0.0, sim=[0.0, 0.0, 0.0], penalty=0.0))
        p['calls'] += 1
        p['actual'] += actual
        assumed_moved += price_factor(model, multipliers) is None
        for i, ratio in enumerate((lo, 1.0, hi)):
            p['sim'][i] += raw * ratio
            totals['sim'][i] += raw * ratio
        p['penalty'] += raw - plain
        totals['penalty'] += raw - plain
        m = by_model[target]
        m['calls'] += 1
        m['prompt_tokens'] += r['input_tokens']
        m['actual'] += actual
    moved = sum(p['actual'] for p in per.values())
    rounded = lambda xs: [round(x, 2) for x in xs]
    rules = [dict(rule=p['rule'], route_to=p['route_to'], calls_moved=p['calls'], actual_units=round(p['actual'], 2),
                  simulated_units=rounded(p['sim']), switch_penalty_units=round(p['penalty'], 2)) for p in per.values()]
    change = lambda s: None if not totals['actual'] else round((s / totals['actual'] - 1) * 100, 1)
    # simulated_units / change_pct are ordered (token-ratio low, 1.0, token-ratio high)
    return dict(schema=SCHEMA, label=LABEL, policy=policy['name'], token_ratio_band=list(band), switch_penalty=switch_penalty,
                calls_priced=priced, calls_unknown_usage_left_out=left_out, calls_moved=sum(p['calls'] for p in per.values()),
                actual_assumed_multiplier_calls=assumed, moved_calls_with_assumed_baseline=assumed_moved, actual_units=round(totals['actual'], 2),
                simulated_units=rounded(totals['sim']), change_pct=[change(s) for s in totals['sim']],
                share_of_actual_units_moved=None if not totals['actual'] else round(moved / totals['actual'], 4),
                switch_penalty_units=round(totals['penalty'], 2), unmoved_calls_on_a_cold_cache=back, rules=rules,
                routed_models={m: dict(calls=v['calls'], prompt_tokens=v['prompt_tokens'], actual_units_moved=round(v['actual'], 2),
                                       multiplier=factor[m]) for m, v in sorted(by_model.items())},
                targets=targets)


def quality_evidence(tasks, rows, meta, multipliers, targets, quality_target=None, window_profiles=None):
    """What recorded outcomes say about each target model (tasks it carried >= 80% of): observed, never simulated."""
    joined = [t for t in outcomes.join(tasks, rows, meta, multipliers, window_profiles) if t['cost'] is not None]
    for t in joined:
        t['_model'] = outcomes._dominant(t, 0)
    out = {}
    for m in targets:
        ts = [t for t in joined if _in(t['_model'], m)]
        k, n = sum(bool(t['passed']) for t in ts), len(ts)
        w = _wilson(k, n)
        verdict = ('no recorded tasks on this model' if not n else
                   'no quality target set' if quality_target is None else
                   'meets target' if w[0] >= quality_target else 'below target' if w[1] < quality_target else 'unclear')
        out[m] = dict(tasks=n, passed=k, pass_rate=_rate(k, n), wilson95=w, small_sample=n < outcomes.MIN_RELIABLE_N, verdict=verdict)
    gate = ('no outcome data' if not tasks else 'not verified: no quality target set' if quality_target is None else
            'verified' if out and all(v['verdict'] == 'meets target' for v in out.values()) else 'not verified')
    return dict(by_model=out, tasks_loaded=len(tasks), tasks_joined=len(joined), quality_target=quality_target, gate=gate)


def render(d):
    q = d['quality']
    cell = lambda x: 'unknown' if x is None else f'{x:+.1f}%'
    lines = [f"tokenscope route simulate: policy {d['policy']!r} ({d['label']})",
             f"calls priced {d['calls_priced']:,} (unknown usage left out {d['calls_unknown_usage_left_out']:,}); moved {d['calls_moved']:,} "
             f"= {_p(d['share_of_actual_units_moved'])} of actual units; switch penalty {'on' if d['switch_penalty'] else 'off'} "
             f"({d['switch_penalty_units']:,.0f} units)",
             f"actual {d['actual_units']:,.0f} units -> simulated {d['simulated_units'][1]:,.0f} ({cell(d['change_pct'][1])}; "
             f"band {d['simulated_units'][0]:,.0f}-{d['simulated_units'][2]:,.0f}, {cell(d['change_pct'][0])} to {cell(d['change_pct'][2])})"]
    if d['unmoved_calls_on_a_cold_cache']:
        lines.append(f"{d['unmoved_calls_on_a_cold_cache']:,} calls that stay on their recorded model follow a moved call and pay the cache penalty")
    if d['moved_calls_with_assumed_baseline']:
        lines.append(f"WARNING: {d['moved_calls_with_assumed_baseline']:,} moved calls ran on a model with no multiplier; their baseline counts 1.0, so the saving on them is not known")
    lines.append(f"quality gate: {q['gate'].upper()} (savings are not a result until this reads verified)")
    for r in d['rules']:
        lines.append(f"  {r['rule']:<14} -> {r['route_to']:<22} moved {r['calls_moved']:>6,}  actual {r['actual_units']:>11,.0f}  "
                     f"simulated {r['simulated_units'][1]:>11,.0f}  (penalty {r['switch_penalty_units']:,.0f})")
    lines.append('recorded quality on each target model (different tasks than the ones re-routed):')
    for m, v in q['by_model'].items():
        ci = '' if not v['wilson95'] else f" [{_p(v['wilson95'][0])}-{_p(v['wilson95'][1])}]"
        lines.append(f"  {m}: {v['passed']}/{v['tasks']} passed{ci}" + (' (small sample)' if v['tasks'] and v['small_sample'] else '')
                     + f" - {v['verdict']}")
    lines += ['caveats:'] + [f'  - {c}' for c in CAVEATS]
    return '\n'.join(lines)


def run(args):
    home = sources.hermes_home(args.home)
    try:
        band = parse_band(args.token_ratio)
        policy = load_policy(args.policy)
        if args.since is not None and args.results:
            raise InputError('--since filters the outcome store; it cannot be combined with --results')
        mult = {**(sources.load_config(home).get('multipliers') or {}), **(args.multipliers or {})}
        rows, meta = sources.load_requests(home, args.profile), sources.load_sessions(home)
        try:
            tasks = (outcomes.load_tasks(args.results, args.format) if args.results else outcomes.load_store(home, args.since)[0])
        except outcomes.NoOutcomes:
            tasks = []
        all_rows = sources.load_requests(home)  # outcome joins follow delegation across every profile
    except (InputError, outcomes.InputError) as e:
        print(f'tokenscope route: {e}', file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, ValueError) as e:  # loading only: a bug in the maths must not read as a data problem
        print(f'tokenscope route: could not read the ledger or state ({type(e).__name__})', file=sys.stderr)
        return 3
    try:
        sim = simulate(rows, meta, mult, policy, time.time() - args.days * 86400, band, not args.no_switch_penalty)
        sim['quality'] = quality_evidence(tasks, all_rows, meta, mult, sim['targets'], args.quality_target, args.profile)
    except (InputError, outcomes.InputError) as e:
        print(f'tokenscope route: {e}', file=sys.stderr)
        return 3
    print(json.dumps(sim, indent=2) if args.json else render(sim))
    return 0
