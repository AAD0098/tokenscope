"""First-run onboarding: ``tokenscope init`` (docs/quickstart.md).

Finds which agents have data on this machine (Hermes ledgers, Claude Code transcripts, Codex sessions, OpenCode
databases), ingests the last three through the same functions as ``tokenscope ingest <agent>``, then shows the top
finding ``tokenscope optimise`` would rank first, so the first run ends on something to look at, and what to run next.
Invariants: agent files are only read; ``--dry-run`` writes nothing and skips the finding; no network or model call; a
failure in one agent, or in the finding step, is reported and never stops the rest (error text is the class name only).
"""

import json
import sqlite3
from collections import Counter
from functools import partial
from pathlib import Path

from . import claudecode, codex, core, opencode, sdk, sources

SCHEMA = 'tokenscope.init.v1'
NEXT = (('optimise', 'every finding: what to change, why, and how to check it worked'),
        ('dashboard', 'one local page over every ledger'),
        ('profile', 'where the context went, repeated reads, costly sessions'))
NONE_FOUND = ('No agent data found. Use Hermes with the TokenScope plugin, or run Claude Code, Codex or OpenCode, '
              'then run `tokenscope init` again.')
ACTIONABLE = ('verified', 'investigate', 'experiment')  # optimise statuses worth leading with; observations are not
NO_FINDING = ('Nothing strong enough to act on in the last 7 days yet. That is a result, not a failure: '
              '`tokenscope optimise` lists what was checked and what evidence is missing.')
FINDING_FAILED = 'The finding step could not run ({}); `tokenscope optimise` shows the same analysis.'
AGENTS = ('hermes', 'claude-code', 'codex', 'opencode')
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
                'agents': [_entry(a, error=err) for a in AGENTS], 'first_finding': None}
    agents = (('claude-code', lambda: claudecode.default_dir(args.claude_dir), claudecode.transcripts,
               claudecode.ingest),
              ('codex', lambda: codex.default_dir(args.codex_dir), lambda r: codex.session_files(r, Counter()),
               codex.ingest),
              ('opencode', lambda: opencode.default_dir(args.opencode_dir),
               lambda r: opencode.databases(r, Counter()), opencode.ingest))
    entries = [_guard('hermes', partial(_hermes, home))]
    for agent, root_of, files_of, ingest in agents:
        entries.append(_guard(agent, partial(_agent, agent, root_of, files_of, ingest, home, args)))
    report = {'schema': SCHEMA, 'home': str(home), 'dry_run': args.dry_run, 'agents': entries, 'first_finding': None}
    if not args.dry_run and any(e['found'] for e in entries):
        report['first_finding'] = first_finding(home, args)
    return report


def first_finding(home, args):
    """The top actionable finding of ``tokenscope optimise`` with its defaults (7 days, every source), trimmed to what
    the first screen needs; ``{'error': class name}`` when the analysis fails, ``{'id': None}`` when nothing qualifies.
    Read-only: the same rules and evidence levels as optimise, no new claim."""
    from . import optimise

    try:  # the whole step, not just build(): a malformed finding must not fail an ingest that already succeeded
        doc = optimise.build(home, source='all', claude_dir=args.claude_dir)
        f = next((f for f in doc['findings'] if f['status'] in ACTIONABLE), None)
        if f is None:
            return {'id': None, 'findings': len(doc['findings'])}
        imp = f['impact']
        return {'id': f['id'], 'rule': f['rule'], 'status': f['status'], 'evidence_level': f['evidence_level'],
                'title': f['title'], 'action': f['recommendation']['action'], 'impact': optimise._impact_line(f),
                'share_of_window_input': imp.get('share_of_window_input'), 'inspect': list(f['inspect']),
                'findings': len(doc['findings'])}
    except Exception as exc:  # noqa: BLE001
        return {'error': type(exc).__name__}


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
                                                                     ('codex-dir', args.codex_dir),
                                                                     ('opencode-dir', args.opencode_dir)) if value)
    nxt = [f'tokenscope {c}{home} - {what}' for c, what in NEXT]
    nxt.append(f'tokenscope init{home}{dirs} - run again later to pick up new sessions')
    tail = [SOME_FAILED] if any(e['error'] for e in report['agents']) else []
    return '\n'.join([*lines, *_finding_lines(report.get('first_finding'), home), '', 'Next', *(f'  {n}' for n in nxt),
                      *([''] + tail if tail else [])])


def _finding_lines(f, home):
    try:  # rendering is part of the finding step: an unexpected value must not fail an init that already ingested
        return _render_finding(f, home)
    except Exception as exc:  # noqa: BLE001
        return ['', FINDING_FAILED.format(type(exc).__name__)]


def _render_finding(f, home):
    if f is None:  # dry run: nothing was ingested, so there is nothing new to analyse
        return []
    if f.get('error'):
        return ['', FINDING_FAILED.format(f['error'])]
    if f['id'] is None:
        return ['', NO_FINDING]
    from .optimise import _LEVEL_TEXT, _TIER_TEXT, clean

    out = ['', f"First thing to look at  [{_TIER_TEXT[f['status']]}]  {f['id']}", f"  {clean(f['title'], 120)}"]
    if f['impact']:
        out.append(f"  {f['impact']}")
    out += [f"  Evidence: {_LEVEL_TEXT[f['evidence_level']]}", f"  Action: {clean(f['action'], 300)}"]
    more = f['findings'] - 1
    out.append(f'  Details and how to verify a change: tokenscope optimise{home}'
               + (f' ({more} more finding(s))' if more > 0 else ''))
    return out


def run(args):
    report = collect(args)
    print(json.dumps(report, indent=2) if args.json else render(report, args))
    return 0
