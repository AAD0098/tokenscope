"""`tokenscope mcp`: a read-only MCP server (JSON-RPC 2.0 over stdio, newline-delimited, spec 2025-06-18) that exposes
TokenScope's existing reports as tools. Stdlib only. It reads the local ledgers and nothing else: no network, no
model calls, no writes. Results carry aggregates and identifiers already in the ledgers (model names, 8-hex session
ids, tool names); never prompts, replies, file paths, command lines or money. stdout carries only JSON-RPC; logs go to
stderr. Weighted units are a proxy, not billing.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

from . import breakdown, dashboard_data as dd, sources
from .optimise import clean

SUPPORTED = ('2025-06-18', '2024-11-05')  # 2025-03-26 allowed JSON-RPC batches, which this server does not answer
MAX_LINE = 1 << 20  # one request line
MAX_TEXT = 64 * 1024  # one tool result (text and structuredContent each)
AGENTS = ('all', 'hermes', 'claude-code', 'codex')
COMPARED = ('hermes', 'claude-code', 'codex')
ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False, 'idempotentHint': True}
ERR_READ = 'TokenScope could not read the ledgers. Run `tokenscope doctor` for details.'
ERR_BIG = 'The result was too large. Use a smaller days value, or pick one agent.'
WORST_KINDS = re.compile(r'idle_gap_cache_rebuilds|results_over_\d+k_tokens|unreferenced_large_results_heuristic')
PROSE = frozenset({'action', 'fix', 'verify', 'limitations', 'risk', 'note', 'heuristic_note', 'caveat', 'conclusion', 'text', 'title'})
NOTE = 'Weighted units are a proxy for token load, not billing. Unknown usage is counted, never treated as zero.'
CAVEATS = {
    'hermes': 'Hermes ledgers record request timing, so latency is available where the route reports it.',
    'claude-code': 'Read from Claude Code transcripts: no request timing, so no latency; some token fields can be unknown.',
    'codex': 'Read from Codex session files: no request timing, so no latency; cache writes are unknown on some builds.',
}

_DAYS = {'type': 'integer', 'minimum': 1, 'maximum': 90, 'default': 7, 'description': 'How many days back to look (1-90).'}
# Tools that also read transcripts / tool results (the slow scan) look back at most 30 days.
_DAYS30 = dict(_DAYS, maximum=30, description='How many days back to look (1-30).')
_AGENT = {'type': 'string', 'enum': list(AGENTS), 'default': 'all',
          'description': "Which agent's ledgers: 'all', 'hermes', 'claude-code' or 'codex'."}
_LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 10, 'description': 'How many rows to return (1-50).'}


def _tool(name, title, description, props):
    return dict(name=name, title=title, description=description, annotations=dict(ANNOTATIONS, title=title),
                inputSchema={'type': 'object', 'properties': props, 'additionalProperties': False})


TOOLS = [
    _tool('usage_summary', 'Token usage summary',
          'Use when the user asks how many tokens they used, or where usage went: totals, per day, per model and per '
          'agent for the last N days, with how many calls had unknown usage.', {'days': _DAYS, 'agent': _AGENT}),
    _tool('expensive_sessions', 'Most expensive sessions',
          'Use when the user asks which sessions used the most tokens. Returns the top sessions by weighted tokens '
          '(an 8-hex session id, model, calls, peak prompt size, cache rebuilds); no session content.',
          {'days': _DAYS, 'agent': _AGENT, 'limit': _LIMIT}),
    _tool('context_waste', 'Context waste findings',
          'Use when the user asks why context fills up or what is wasted: repeated file reads, very large tool results '
          'and idle-gap cache rebuilds, with counts and token estimates, plus the current context-window meter.',
          {'days': _DAYS30, 'agent': _AGENT}),
    _tool('recommendations', 'Ranked recommendations',
          "Use when the user asks what to change to use fewer tokens. Returns TokenScope's rule-based findings with "
          'evidence level, impact, risk, limitations and how to verify. Nothing is applied and no savings are promised.',
          {'days': _DAYS30, 'agent': _AGENT}),
    _tool('cache_efficiency', 'Prompt-cache efficiency',
          'Use when the user asks about prompt caching: cache-read share of input, cache-write tokens, per day and per '
          'model, and idle-gap cache rebuilds.', {'days': _DAYS30, 'agent': _AGENT}),
    _tool('compare_agents', 'Compare agents',
          'Use when the user asks how Hermes, Claude Code and Codex compare: calls, weighted tokens, cache share, '
          'unknown counts and what each source can and cannot measure (for example no latency from transcripts).',
          {'days': _DAYS}),
]
BY_NAME = {t['name']: t for t in TOOLS}


def _only(home, agent):
    """Ledger names for an agent choice (None = every ledger). No match gives a name nothing carries, never 'all'."""
    if agent == 'all':
        return None
    if agent == 'hermes':
        return [n for n, _ in sources.profile_dirs(home, agents=False)] or ['-none-']
    return [f'agent:{agent}']


def _label(profile):
    return profile[6:] if profile.startswith('agent:') else 'hermes'


def _agg(home, only, days, now):
    """Aggregate of the requests in the window: calls, weighted, unknown counts, token sums, cache share, latency."""
    since = now - days * 86400
    rows = sources.load_requests(home, only, since)
    meta = sources.load_sessions(home, only)
    mult = sources.load_config(home).get('multipliers')
    w, w_unknown = breakdown._wsum(rows, meta, mult)
    sums, unknown = breakdown._sums(rows)
    lat = [r['ended_at'] - r['started_at'] for r in rows if r['ended_at'] is not None and r['ended_at'] >= r['started_at']]
    return dict(calls=len(rows), weighted=None if w is None else round(w), unknown_usage_calls=w_unknown, **sums,
                unknown_rows=unknown, cache_read_share=breakdown._cache_share(rows), latency_p50_s=breakdown._pct(lat, 0.5))


def _by_agent(home, days, now, names=COMPARED):
    return {a: _agg(home, _only(home, a), days, now) for a in names}


def _num(v):
    return 'unknown' if v is None else f'{v:,}'


def _pct(v):
    return 'unknown' if v is None else f'{v * 100:.0f}%'


def usage_summary(home, a, now):
    only = _only(home, a['agent'])
    total = _agg(home, only, a['days'], now)
    models = dd.models(home, only, a['days'], now)['models'][:10]
    trend = dd.trend(home, only, a['days'], now)
    days = [{k: b[k] for k in ('day', 'covered', 'calls', 'weighted', 'input_tokens', 'output_tokens')} for b in trend['buckets']]
    out = dict(days=a['days'], agent=a['agent'], note=NOTE, totals=total,
               by_agent=_by_agent(home, a['days'], now) if a['agent'] == 'all' else None,
               by_model=[{k: m[k] for k in ('model', 'calls', 'weighted', 'share_pct', 'input_tokens', 'output_tokens')} for m in models],
               by_day=days)
    text = (f"Last {a['days']} days ({a['agent']}): {total['calls']:,} calls, {_num(total['weighted'])} weighted units "
            f"({total['unknown_usage_calls']} calls with unknown usage). " +
            ('; '.join(f"{_scrub(m['model'])} {_num(m['weighted'])}" for m in models[:3]) or 'No model data.') + f' {NOTE}')
    return text, out


def expensive_sessions(home, a, now):
    only = _only(home, a['agent'])
    since = now - a['days'] * 86400
    rows = sources.load_requests(home, only, since)
    d = breakdown.sessions_report(rows, sources.load_sessions(home, only), sources.load_config(home).get('multipliers'), a['limit'])
    keep = ('session', 'model', 'calls', 'weighted', 'weighted_unknown_rows', 'peak_prompt_tokens', 'cache_rebuilds',
            'duration_s', 'first_call', 'last_call', 'delegated')
    sessions = [dict({k: s[k] for k in keep}, agent=_label(s['profile'])) for s in d['sessions']]
    out = dict(days=a['days'], agent=a['agent'], note=NOTE, total_sessions=d['total_sessions'], sessions=sessions)
    text = (f"Top {len(sessions)} of {d['total_sessions']} sessions, last {a['days']} days: " +
            '; '.join(f"{s['session']} ({s['agent']}) {_num(s['weighted'])} units, {s['calls']} calls" for s in sessions[:5]) + f'. {NOTE}')
    return text, out


def _waste(home, only, days, now):
    d = dd.waste(home, only, days, now)
    found = []
    for f in d['findings']:  # 'worst' only for kinds known to carry a tool name or an idle-gap bucket, never a file or command
        found.append({k: f[k] for k in ('kind', 'what', 'count', 'tokens', 'heuristic', 'fix')} |
                     ({'worst': f['worst']} if WORST_KINDS.fullmatch(f['kind']) else {}))
    return d, found


def context_waste(home, a, now):
    only = _only(home, a['agent'])
    d, found = _waste(home, only, a['days'], now)
    ctx = None
    if a['agent'] in ('all', 'hermes'):
        c = dd.context(home, only if a['agent'] == 'hermes' else None, now)
        ctx = {k: c[k] for k in ('status', 'context_tokens', 'cap', 'pct', 'handoff_soon', 'handoff_now')}
    out = dict(days=a['days'], agent=a['agent'], note=d['estimate_note'], heuristic_note=d['heuristic_note'], findings=found, context=ctx)
    text = (f"Last {a['days']} days ({a['agent']}): " + ('; '.join(f"{f['what']}: {f['count']} (~{_num(f['tokens'])} tokens)" for f in found)
                                                           or 'no waste findings') + '. Token figures are estimates.')
    return text, out


def recommendations(home, a, now):
    d = dd.optimise(home, _only(home, a['agent']), a['days'], now)
    keep = ('priority', 'id', 'rule', 'status', 'evidence_level', 'title', 'scope', 'impact', 'action', 'risk', 'verify',
            'limitations', 'overlaps_with')
    out = dict(days=a['days'], agent=a['agent'], note=d['note'], conclusion=d['conclusion'], coverage=d['coverage'],
               total=d['total'], findings=[{k: f[k] for k in keep} for f in d['findings']])
    text = (f"{d['conclusion']}: {d['total']} finding(s), last {a['days']} days. " +
            ' '.join(f"{f['priority']}. {_scrub(f['title'], 'title')} [{f['evidence_level']}]." for f in out['findings']) + f" {d['note']}.")
    return text, out


def cache_efficiency(home, a, now):
    only = _only(home, a['agent'])
    keep = ('calls', 'input_tokens', 'cached_input_tokens', 'cache_write_tokens', 'unknown_rows', 'cache_read_share')
    total = {k: v for k, v in _agg(home, only, a['days'], now).items() if k in keep}
    models = [{k: m[k] for k in ('model', 'calls', 'cache_read_share', 'cached_input_tokens', 'cache_write_tokens')}
              for m in dd.models(home, only, a['days'], now)['models'][:10]]
    byday = [{k: b[k] for k in ('day', 'covered', 'cache_read_share')} for b in dd.trend(home, only, a['days'], now)['buckets']]
    _, found = _waste(home, only, a['days'], now)
    rebuilds = next((f for f in found if f['kind'] == 'idle_gap_cache_rebuilds'), None)
    out = dict(days=a['days'], agent=a['agent'], note=NOTE, totals=total, by_model=models, by_day=byday, idle_rebuilds=rebuilds)
    text = (f"Cache-read share {_pct(total['cache_read_share'])}, cache-write tokens {_num(total['cache_write_tokens'])} "
            f"(last {a['days']} days, {a['agent']}). " + (f"{rebuilds['count']} idle-gap rebuilds, ~{_num(rebuilds['tokens'])} tokens."
                                                          if rebuilds else 'No idle-gap rebuilds found.'))
    return text, out


def compare_agents(home, a, now):
    agents = {}
    for name, v in _by_agent(home, a['days'], now).items():
        agents[name] = dict(v, latency_available=v['latency_p50_s'] is not None, caveat=CAVEATS[name],
                            has_data=v['calls'] > 0)
    out = dict(days=a['days'], note=NOTE + ' Agents report different fields, so compare shares, not absolute totals.', agents=agents)
    text = (f"Last {a['days']} days: " + '; '.join(f"{n} {v['calls']:,} calls, {_num(v['weighted'])} units, cache {_pct(v['cache_read_share'])}"
                                                  for n, v in agents.items()) + '. Transcript sources (Claude Code, Codex) have no latency.')
    return text, out


RUN = dict(usage_summary=usage_summary, expensive_sessions=expensive_sessions, context_waste=context_waste,
           recommendations=recommendations, cache_efficiency=cache_efficiency, compare_agents=compare_agents)


_PATHISH = re.compile(r'[A-Za-z]:[\\/]\S*|(?:[\\/][\w.~-]+){2,}[\\/]?')
# Claude Code's path-encoded project dirs (C--Users-me-source-repos-app, -home-me-app). The ledger carries no cwd, so the
# real directory cannot be recovered. This machine's home dir is stripped from the front (Claude Code encodes every
# non-alphanumeric as '-'), which keeps hyphenated names intact: 'source-repos-my-app'. A dir that does not start with
# it (another user or machine) cannot be split safely, so it becomes an opaque 'project-<8 hex>'.
_ENCODED = re.compile(r'\b[A-Za-z]--[\w.-]+|(?<![\w-])-(?:Users|home|mnt|root)-[\w.-]+')  # mnt: WSL -mnt-c-Users-…


def _project(m):
    enc = m.group().rstrip('-')
    home = re.sub(r'[^A-Za-z0-9]', '-', str(Path.home())).rstrip('-').lower()
    if enc.lower() == home:
        return 'home'
    if enc.lower().startswith(home + '-'):
        return enc[len(home) + 1:]
    return 'project-' + sources.sid8(enc)


def _text(s):
    return _PATHISH.sub('<path>', _ENCODED.sub(_project, s))


def _scrub(v, key=''):
    """Text that came from session logs reaches the model: control characters and paths removed, every string capped
    (80 characters; 300 for fixed advice prose). Applied recursively to the whole payload."""
    if isinstance(v, str):
        return clean(_text(v), 300 if key in PROSE else 80)
    if isinstance(v, dict):
        return {k: _scrub(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_scrub(x, key) for x in v]
    return v


def _args(tool, given):
    """Validated arguments with defaults, or an error text naming the parameter (never its value)."""
    if given is None:
        given = {}
    if not isinstance(given, dict):
        return None, 'arguments must be an object'
    props = tool['inputSchema']['properties']
    if any(k not in props for k in given):
        return None, 'unknown parameter'
    out = {}
    for name, spec in props.items():
        v = given.get(name, spec['default'])
        if spec['type'] == 'integer':
            if type(v) is not int or not spec['minimum'] <= v <= spec['maximum']:
                return None, f"{name} must be an integer from {spec['minimum']} to {spec['maximum']}"
        elif v not in spec['enum'] or type(v) is not str:
            return None, f"{name} must be one of: {', '.join(spec['enum'])}"
        out[name] = v
    return out, None


MEMO_MAX = 32
_memo = {}  # (tool, args, ledger stamp, minute) -> (text, data, json): a repeated question costs no second scan


def _stamp(home):
    """Size and mtime of every file a report reads: a changed ledger changes the key."""
    out = []
    for _n, d in sources.profile_dirs(home):
        for f in ('tokenscope/ledger.sqlite3', 'tokenscope/ledger.sqlite3-wal', 'state.db', 'state.db-wal', 'tokenscope/limits.json'):
            try:
                st = os.stat(d / f)
                if st.st_size == 0:
                    continue  # a reader's empty -wal sidecar must not change the key
                out.append((str(d / f), st.st_mtime_ns, st.st_size))
            except OSError:
                pass
    return tuple(out)


def call_tool(home, name, arguments, now=None):
    """A tools/call result dict. Fixed error texts only; details go to stderr."""
    def fail(text):
        return {'content': [{'type': 'text', 'text': text}], 'isError': True}

    args, err = _args(BY_NAME[name], arguments)
    if err:
        return fail(f'Invalid arguments: {err}.')
    now = now or time.time()
    key = (name, tuple(sorted(args.items())), _stamp(home), int(now // 60))
    if key not in _memo:
        saved, sources.SCAN_TTL = sources.SCAN_TTL, 30  # the loads inside one call share a ledger scan
        try:
            text, data = RUN[name](home, args, now)
            data = _scrub(data)
            blob = json.dumps(data, separators=(',', ':'))
        except Exception as e:  # noqa: BLE001 - a broken ledger must not kill the server
            print(f'tokenscope mcp: {name} failed: {type(e).__name__}', file=sys.stderr)
            return fail(ERR_READ)
        finally:
            sources.SCAN_TTL = saved
            sources.scan_cache_clear()
        if len(_memo) >= MEMO_MAX:
            _memo.pop(next(iter(_memo)))
        _memo[key] = (text, data, blob)
    text, data, blob = _memo[key]
    if len(blob) > MAX_TEXT:
        return fail(ERR_BIG)
    return {'content': [{'type': 'text', 'text': clean(_text(text), 4000)}], 'structuredContent': data, 'isError': False}


def _err(rid, code, message):
    return {'jsonrpc': '2.0', 'id': rid, 'error': {'code': code, 'message': message}}


def handle(msg, home, now=None):
    """The JSON-RPC response for one decoded message, or None for a notification."""
    if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or not isinstance(msg.get('method'), str):
        return _err(msg.get('id') if isinstance(msg, dict) and type(msg.get('id')) in (int, str) else None, -32600, 'Invalid Request')
    if 'id' not in msg:
        return None  # notifications (notifications/initialized, cancelled, ...) need no answer
    rid, method, params = msg['id'], msg['method'], msg.get('params') or {}
    if type(rid) not in (int, str) or not isinstance(params, dict):
        return _err(rid if type(rid) in (int, str) else None, -32600, 'Invalid Request')
    if method == 'initialize':
        from .cli import _version

        asked = params.get('protocolVersion')
        result = {'protocolVersion': asked if asked in SUPPORTED else SUPPORTED[0], 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'tokenscope', 'title': 'TokenScope', 'version': _version()}}
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': TOOLS}
    elif method == 'tools/call':
        name = params.get('name')
        if not isinstance(name, str) or name not in BY_NAME:
            return _err(rid, -32602, 'Unknown tool')
        result = call_tool(home, name, params.get('arguments'), now)
    else:
        return _err(rid, -32601, 'Method not found')
    return {'jsonrpc': '2.0', 'id': rid, 'result': result}


def _send(out, obj):
    out.write(json.dumps(obj, separators=(',', ':')).encode() + b'\n')
    out.flush()


def serve(stdin, stdout, home, now=None):
    """Read newline-delimited JSON-RPC from binary `stdin` until EOF; write responses to binary `stdout`."""
    while True:
        line = stdin.readline(MAX_LINE + 1)
        if not line:
            return 0
        if len(line) > MAX_LINE and not line.endswith(b'\n'):
            while (rest := stdin.readline(MAX_LINE)) and not rest.endswith(b'\n'):
                pass  # discard the remainder of the oversize line
            _send(stdout, _err(None, -32600, 'Request too large'))
            continue
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):  # includes bad UTF-8
            _send(stdout, _err(None, -32700, 'Parse error'))
            continue
        try:
            reply = handle(msg, home, now)
        except Exception as e:  # noqa: BLE001 - never let one request end the session
            print(f'tokenscope mcp: internal error: {type(e).__name__}', file=sys.stderr)
            reply = _err(msg.get('id') if isinstance(msg, dict) and type(msg.get('id')) in (int, str) else None, -32603, 'Internal error')
        if reply is not None:
            _send(stdout, reply)


def run(args):
    home = sources.hermes_home(args.home)
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # a stray print() in any imported module goes to stderr, never into the protocol stream
    try:
        return serve(sys.stdin.buffer, out, home)
    except KeyboardInterrupt:
        return 0
    except OSError as e:  # a closed pipe is BrokenPipeError, or EINVAL on Windows: a clean exit, but say what it was
        print(f'tokenscope mcp: I/O error, exiting: {type(e).__name__} {e.errno}', file=sys.stderr)
        return 0
