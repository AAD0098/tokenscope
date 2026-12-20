"""``tokenscope share``: a sanitised summary that is safe to paste into a public issue (docs/validate.md).

Built from an allowlist, never by redacting a fuller document: only versions, the platform family, per-agent ledger
counts, coverage counts and per-finding rule / status / evidence level / share are copied out. No path, project,
session id, model name, tool or server name, file name, finding id or free text can appear, because no field that
could hold one is ever read into the output. Read-only; no network or model call. Schema ``tokenscope.share.v1``.
"""

import json
import platform
import re
import sqlite3
import sys
import time

from . import sdk, sources

SCHEMA = 'tokenscope.share.v1'
RULE = re.compile(r'R\d{2}')
VERSION = re.compile(r'\d+(\.\d+){1,3}((a|b|rc|\.dev)\d+)?')  # a published release version; no local '+tag'
# Errors are reported as the first listed class they are an instance of (most specific first), never by their own name
ERRORS = (sqlite3.OperationalError, sqlite3.DatabaseError, json.JSONDecodeError, UnicodeDecodeError, PermissionError,
          FileNotFoundError, OSError, MemoryError, RecursionError, KeyError, IndexError, TypeError, ValueError,
          RuntimeError)
OS_NAMES = frozenset({'Windows', 'Linux', 'Darwin', 'FreeBSD'})
CAPABILITY_KEYS = frozenset({'token_usage', 'cache_accounting', 'tool_attribution', 'delegation', 'failed_calls',
                             'verified_outcomes', 'provider_billing'})
AGENTS = ('claude-code', 'codex', 'opencode')
COVERAGE = ('requested_days', 'covered_days', 'retention_limited', 'calls', 'main_calls', 'unknown_usage_calls',
            'cache_unreported_calls', 'failed_calls_recorded', 'tool_results', 'tool_result_input_tokens',
            'gaps_over_12h')
CAPABILITY_VALUES = frozenset({'available', 'partial', 'unavailable', 'not recorded', 'not established', 'recorded'})
NOTE = ('Counts and rule outcomes only: no paths, project, session, model, tool or file names. '
        'Read it before you post it.')


def _ledger_rows(home, agent=None):
    """Request rows in one agent's ledger (or every Hermes profile ledger), None when unreadable: unknown, never 0."""
    from .init import _count

    if agent:
        path = sdk.ledger_path(home, agent)
        return _count(path) if path.is_file() else 0
    counts = [_count(d / 'tokenscope' / 'ledger.sqlite3') for _n, d in sources.profile_dirs(home, agents=False)
              if (d / 'tokenscope' / 'ledger.sqlite3').is_file()]
    return None if any(c is None for c in counts) else sum(counts)


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def build(home, days=7, claude_dir=None):
    from . import optimise

    agents = {'hermes': _guarded(lambda: _ledger_rows(home))}
    agents.update({a: _guarded(lambda a=a: _ledger_rows(home, a)) for a in AGENTS})
    t = time.perf_counter()
    try:
        doc = optimise.build(home, days=days, source='all', claude_dir=claude_dir)
        error = None
    except Exception as exc:  # noqa: BLE001 - a failed analysis is itself the thing worth reporting; class name only
        doc, error = None, next((c.__name__ for c in ERRORS if isinstance(exc, c)), 'Exception')
    seconds = round(time.perf_counter() - t, 2)
    from .cli import _version

    ver, system = str(_version()), platform.system()
    out = {'schema': SCHEMA, 'note': NOTE, 'tokenscope': ver if VERSION.fullmatch(ver) else 'unknown',
           'python': '.'.join(map(str, sys.version_info[:2])), 'os': system if system in OS_NAMES else 'other',
           'generated_on': time.strftime('%Y-%m-%d', time.gmtime()), 'ledger_rows': agents,
           'optimise': {'error': error, 'seconds': seconds}}
    if doc is None:
        return out
    cov = doc['coverage']
    out['optimise'] = {
        'error': None, 'seconds': seconds, 'window_days': _num(doc['window_days']),
        'coverage': {k: (cov[k] if isinstance(cov.get(k), bool) else _num(cov.get(k))) for k in COVERAGE},
        'outcomes': {k: _num((cov.get('outcomes') or {}).get(k)) for k in ('tasks', 'joined')},
        # capability keys are fixed source names and values a closed set; anything else is dropped, not copied
        'capabilities': {src: {k: v for k, v in caps.items()
                               if k in CAPABILITY_KEYS and isinstance(v, str) and v in CAPABILITY_VALUES}
                         for src, caps in doc['capabilities'].items() if src in ('hermes', 'sdk', *AGENTS)},
        # rule, status and evidence level are checked against closed sets too, so even a malformed finding copies no text
        'findings': [{'rule': f['rule'] if RULE.fullmatch(str(f.get('rule'))) else None,
                      'status': f['status'] if f.get('status') in optimise._TIER_TEXT else None,
                      'evidence_level': f['evidence_level'] if f.get('evidence_level') in optimise._LEVEL_TEXT else None,
                      'share_of_window_input': _num(f['impact'].get('share_of_window_input')),
                      'impact_qualifier': f['impact'].get('qualifier') if f['impact'].get('qualifier') in optimise._QUAL else None}
                     for f in doc['findings']],
        'rule_errors': len(doc.get('rule_errors') or [])}
    return out


def _guarded(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one unreadable ledger is reported as unknown, never as a failure or a zero
        return None


def run(args):
    home = sources.hermes_home(args.home)
    print(json.dumps(build(home, args.days, getattr(args, 'claude_dir', None)), indent=2))
    return 0
