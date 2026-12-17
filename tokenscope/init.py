"""First-run onboarding: ``tokenscope init`` (docs/quickstart.md).

Finds which agents have data on this machine (Hermes ledgers, Claude Code transcripts, Codex sessions), ingests the
last two through the same functions as ``tokenscope ingest claude-code`` / ``codex``, and prints what to run next.
Invariants: agent files are only read; ``--dry-run`` writes nothing; no network or model call; a failure in one agent
is reported on its own line and never stops the others (error text is the exception class name only).
"""

import json
import sqlite3
from collections import Counter
from functools import partial
from pathlib import Path

from . import claudecode, codex, core, sdk, sources

SCHEMA = 'tokenscope.init.v1'
NEXT = (('dashboard', 'one local page over every ledger'),
        ('profile', 'where the context went, repeated reads, costly sessions'),
        ('optimise', 'what to change, why, and how to check it'))
NONE_FOUND = ('No agent data found. Use Hermes with the TokenScope plugin, or run Claude Code or Codex, '
              'then run `tokenscope init` again.')
SOME_FAILED = 'Some agent data could not be read: see the error lines above.'
SHELL_SPECIAL = set('$`"\'&;()|<>*?![]{}~#%^')


def _entry(agent, **kw):
    """One agent's report. Every entry has every key (stable tokenscope.init.v1 shape); ``ledgers`` and ``unreadable``
    are counted for Hermes only and are None for the others."""
    return {'agent': agent, 'found': False, 'path': None, 'calls': None, 'ingested': None, 'requests': None,
            'ledgers': None, 'unreadable': None, 'error': None, **kw}


def _guard(agent, fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - one agent failing must not stop the others; class name only
        return _entry(agent, error=type(exc).__name__)


def _count(db_path):
    """Rows in a ledger, or None when it is missing or unreadable (unknown, never zero). Read-only."""
    try:
        with core.reader(db_path) as db:
            return None if db is None else db.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
    except (OSError, sqlite3.Error):
        return None


def _hermes(home):
    ledgers = [d / 'tokenscope' / 'ledger.sqlite3' for _n, d in sources.profile_dirs(home, agents=False)]
    ledgers = [p for p in ledgers if p.is_file()]
    counts = [_count(p) for p in ledgers]
    known = [c for c in counts if c is not None]
    return _entry('hermes', found=bool(ledgers), path=str(home) if ledgers else None, ledgers=len(ledgers),
                  unreadable=len(counts) - len(known), requests=sum(known) if known else None)


def _agent(agent, root_of, files_of, ingest, home, args):
    root = root_of()
    out = _entry(agent, path=str(root))
    files = files_of(root) if root.is_dir() else []
    if not files:
        return out
    res = ingest(root, home, args.since, args.dry_run)
    ledger = sdk.ledger_path(home, agent)
    out.update(found=True, calls=res['calls'], ingested=None if args.dry_run else res['written'],
               requests=_count(ledger) if ledger.exists() else 0)  # no ledger yet is a known 0; unreadable is None
    return out


def collect(args):
    try:
        home = sources.hermes_home(args.home)
    except Exception as exc:  # noqa: BLE001 - nowhere to read or write: report it on every line
        err = type(exc).__name__
        return {'schema': SCHEMA, 'home': None, 'dry_run': args.dry_run,
                'agents': [_entry(a, error=err) for a in ('hermes', 'claude-code', 'codex')]}
    agents = (('claude-code', lambda: claudecode.default_dir(args.claude_dir), claudecode.transcripts,
               claudecode.ingest),
              ('codex', lambda: codex.default_dir(args.codex_dir), lambda r: codex.session_files(r, Counter()),
               codex.ingest))
    entries = [_guard('hermes', partial(_hermes, home))]
    for agent, root_of, files_of, ingest in agents:
        entries.append(_guard(agent, partial(_agent, agent, root_of, files_of, ingest, home, args)))
    return {'schema': SCHEMA, 'home': str(home), 'dry_run': args.dry_run, 'agents': entries}


def _n(value):
    return 'unknown' if value is None else value


def _line(e, dry_run):
    name = f"{e['agent']:<12}"
    if e['error']:
        return f"{name}error: {e['error']}" + (f" ({e['path']})" if e['path'] else '')
    if not e['found']:
        return f"{name}not found" + (f" ({e['path']})" if e['path'] else '')
    if e['agent'] == 'hermes':
        total = f"{_n(e['requests'])} requests"
        if e['unreadable'] and e['requests'] is not None:
            total = f"at least {e['requests']} requests ({e['unreadable']} ledger(s) could not be read)"
        return f"{name}found, {e['ledgers']} ledger(s) in {e['path']}, {total}"
    if dry_run:
        return (f"{name}found in {e['path']}, {e['calls']} requests read from its files, "
                f"{_n(e['requests'])} already in its ledger (dry run: nothing written)")
    return f"{name}found in {e['path']}, {e['ingested']} new, {_n(e['requests'])} requests in its ledger"


def _quote(path):
    """A path as a pasteable shell word: forward slashes (bash would eat backslashes), double-quoted when it holds
    whitespace or shell punctuation. Only a hint: a path containing ``"``, ``$`` or a backtick may still need care."""
    text = Path(path).as_posix()
    return f'"{text}"' if any(c.isspace() or c in SHELL_SPECIAL for c in text) else text


def render(report, args):
    lines = [_line(e, report['dry_run']) for e in report['agents']]
    if not any(e['found'] for e in report['agents']):
        failed = any(e['error'] for e in report['agents'])
        return '\n'.join([*lines, '', SOME_FAILED if failed else NONE_FOUND])
    home = f' --home {_quote(args.home)}' if args.home else ''
    dirs = ''.join(f' --{flag} {_quote(value)}' for flag, value in (('claude-dir', args.claude_dir),
                                                                     ('codex-dir', args.codex_dir)) if value)
    nxt = [f'tokenscope {c}{home} - {what}' for c, what in NEXT]
    nxt.append(f'tokenscope init{home}{dirs} - run again later to pick up new sessions')
    tail = [SOME_FAILED] if any(e['error'] for e in report['agents']) else []
    return '\n'.join([*lines, '', 'Next', *(f'  {n}' for n in nxt), *([''] + tail if tail else [])])


def run(args):
    report = collect(args)
    print(json.dumps(report, indent=2) if args.json else render(report, args))
    return 0
