"""Read-only JSON CLI for a profile ledger."""

import argparse
import contextlib
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from . import core
from .core import LEDGER_SCHEMA_VERSION, inspect_task, reader, summary
from .diagnose import DEFAULT_WEIGHTS, TTL_1H_WEIGHT


def _default_db():
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        if not os.environ.get('HERMES_HOME'):
            raise ValueError('set HERMES_HOME or pass --db when running outside Hermes') from None
        home = Path(os.environ['HERMES_HOME'])
    else:
        home = get_hermes_home()
    return home / 'tokenscope' / 'ledger.sqlite3'


def _health(db_path, doctor=False):
    result = {'mode': 'observe', 'db_path': str(db_path), 'ledger': 'not_initialized',
              'observer_liveness': 'unknown', 'counters': {}, 'last_completion_at': None}
    with reader(db_path) as db:
        if db is None:
            if doctor:
                result['integrity'] = 'not_checked'
            return result
        result['ledger'] = 'initialized'
        result['counters'] = dict(db.execute('SELECT name, count FROM observer_health'))
        result['last_completion_at'] = db.execute('SELECT max(ended_at) FROM requests').fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'ledger_meta'").fetchone():
            errors = dict(db.execute("SELECT name, value FROM ledger_meta WHERE name IN ('last_write_error', 'last_maintenance_error')"))
            if errors:  # text of the newest failure behind the write_errors / maintenance_errors counters
                result['last_errors'] = errors
        if doctor:
            result['journal_mode'] = db.execute('PRAGMA journal_mode').fetchone()[0]
            result['schema_version'] = db.execute('PRAGMA user_version').fetchone()[0]
            result['schema_supported'] = LEDGER_SCHEMA_VERSION  # above it: a newer tokenscope wrote this ledger
            result['integrity'] = ('ok' if [row[0] for row in db.execute('PRAGMA quick_check')] == ['ok']
                                   else 'failed')
    return result


FIX_SHIM = 'uv tool install --force --reinstall git+https://github.com/bdaly3412/tokenscope  (or pipx install --force ...)'


def _on_path(name):
    """The first executable ``name`` on PATH, never one found in the current directory (Windows searches it first, and
    a file a repository planted there must not be run by `doctor`) nor via a relative PATH entry. PATH is walked here
    rather than through ``shutil.which`` so that rule holds on every Python and platform."""
    cwd = os.path.normcase(str(Path.cwd().resolve()))
    # Windows cannot run an extensionless file (e.g. a bash shim), so only PATHEXT names count there, as in shutil.which
    pathext = os.environ.get('PATHEXT') or '.COM;.EXE;.BAT;.CMD'  # set-but-empty falls back too, as in shutil.which
    exts = [''] if os.name != 'nt' else [e.strip() for e in pathext.split(';') if e.strip()]
    for entry in filter(None, os.environ.get('PATH', '').split(os.pathsep)):
        if not os.path.isabs(entry):  # a relative entry resolves against the cwd, where a repository can plant a file
            continue
        try:  # a malformed entry (bad characters, unreachable UNC share) is skipped, not a doctor crash
            folder = Path(entry)
            if os.path.normcase(str(folder.resolve())) == cwd:  # where it really points: a symlink to cwd is skipped
                continue
            for ext in exts:
                hit = folder / (name + ext)
                if hit.is_file() and os.access(hit, os.X_OK):
                    return str(hit)
        except (OSError, ValueError):
            continue
    return None


def _run_probe(cmd, timeout):
    """Run ``cmd``; return (returncode, first line of stderr or stdout). Output goes to temp files, not pipes, so a
    grandchild that inherits them cannot hold this call open; on a timeout the whole process tree is killed, then
    ``subprocess.TimeoutExpired`` is raised."""
    windows = os.name == 'nt'
    with tempfile.TemporaryFile('w+', encoding='utf-8', errors='replace') as out, \
            tempfile.TemporaryFile('w+', encoding='utf-8', errors='replace') as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                **({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if windows else {'start_new_session': True}))
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            if windows:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    core.taskkill_tree(proc.pid)
            else:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.kill()
            proc.wait()
            raise
        err.seek(0)
        out.seek(0)
        lines = (err.read(4096) or out.read(4096)).strip().splitlines()
        return proc.returncode, lines[0] if lines else ''


def _shim_problem():
    """(path, reason) when the `tokenscope` found on PATH cannot start (a tool environment that was deleted leaves its
    launcher behind), else None. Only runs `<it> --version`; nothing is changed or written."""
    exe = _on_path('tokenscope')
    if exe is None:
        return None
    if os.path.islink(exe) and not os.path.exists(exe):
        return exe, 'dangling symlink'
    try:
        code, line = _run_probe([exe, '--version'], 15)
    except (OSError, subprocess.SubprocessError) as error:
        return exe, type(error).__name__
    if code == 0:
        return None
    return exe, core.error_text(RuntimeError(line or f'exit {code}'))


def _doctor_extras(db_path):
    """Checks beyond the ledger itself: study mode, and a PATH launcher whose environment is gone. Warnings only."""
    out, warnings = {'study_mode': core.study_mode()}, []
    if out['study_mode']:
        try:
            used, ceiling = core.ledger_bytes(db_path), core.max_ledger_bytes()
        except (OSError, ValueError):
            used = ceiling = None
        share = f' ({used / ceiling:.0%} of the {ceiling:,}-byte ceiling TOKENSCOPE_MAX_BYTES)' if ceiling else ''
        warnings.append('TOKENSCOPE_STUDY=1: time-based pruning is OFF, the ledger grows until its size ceiling' + share
                        + '; at the ceiling new rows are REFUSED (counted as dropped). Export or archive before then.')
        if ceiling and used / ceiling >= 0.9:
            warnings.append('study mode: the ledger is above 90% of its size ceiling; raise TOKENSCOPE_MAX_BYTES or export now')
    shim = _shim_problem()
    if shim:
        out['shim'] = {'path': shim[0], 'problem': shim[1], 'fix': FIX_SHIM}
        warnings.append(f'the `tokenscope` on PATH ({shim[0]}) does not start ({shim[1]}). Fix: {FIX_SHIM}')
    out['warnings'] = warnings
    return out


V2 = {'tools', 'projects', 'waste', 'windows', 'today', 'week', 'context', 'whatif', 'compress-audit', 'models', 'sessions', 'trend',
      'anomalies', 'latency'}


# Commands that read the ledger given by the global --db. Every other report reads the ledgers under a home.
DB_COMMANDS = frozenset({'stats', 'status', 'doctor', 'diagnose', 'cachebust', 'task'})
# Home-based reports that only read: --db may scope these to one ledger (see _scope_to_db). Commands that write
# under the home (budgets --write) or elsewhere (ingest, alert) refuse --db rather than redirect their writes.
DB_SCOPED = frozenset(V2 | {'profile', 'optimise', 'optimize', 'export', 'report', 'check', 'outcomes', 'counterfactual',
                           'cache-sim'})


def _scope_to_db(args):
    """A home-based report was given --db. Honour it as the profile dir that holds that ledger
    (``<dir>/tokenscope/ledger.sqlite3``): that one ledger is read, and it is said on stderr. Anything else fails
    loudly rather than silently reading every ledger under the default home."""
    db = Path(args.db).resolve()  # a relative `ledger.sqlite3` counts only when the cwd is <dir>/tokenscope
    fold = str.casefold if os.name == 'nt' else str  # Windows paths ignore case, POSIX names are compared exactly
    canonical = db.parent.parent / 'tokenscope' / 'ledger.sqlite3'  # what the home-based reader will open
    named = fold(db.name) == 'ledger.sqlite3' and fold(db.parent.name) == 'tokenscope'
    if not named:  # a case-insensitive POSIX volume (macOS APFS default): the same file under another spelling
        with contextlib.suppress(OSError):
            named = db.is_file() and os.path.samefile(db, canonical)
    if named and args.command in DB_SCOPED and hasattr(args, 'home') and hasattr(args, 'profile'):
        if args.home is not None or args.profile:
            print(f'tokenscope {args.command}: --db already names the one ledger to read; drop --home/--profile '
                  'or drop --db.', file=sys.stderr)
            return False
        args.home, args.profile = db.parent.parent, ['default']
        print(f'tokenscope: --db scopes `{args.command}` to the one ledger {db}', file=sys.stderr)
        return True
    print(f'tokenscope {args.command}: --db is not supported here (it reads the ledgers under a Hermes home). '
          'Use --home <dir>, where <dir>/tokenscope/ledger.sqlite3 is your ledger, or --db <dir>/tokenscope/ledger.sqlite3.',
          file=sys.stderr)
    return False


def _tool_results(args, home, only, since, big=20_000):
    """Tool results from the chosen --source (Hermes state.db, Claude Code transcripts, or both)."""
    from . import claudecode, sources

    out = sources.load_tool_results(home, only, since, big) if args.source in ('hermes', 'all') else []
    if args.source in ('claude-code', 'all'):
        out += claudecode.load_tool_results(claudecode.default_dir(args.claude_dir), since, big)
    return out


def _v2(args):
    import time

    from . import attrib, sources, summary

    home, only, now = sources.hermes_home(args.home), args.profile, time.time()
    if not any((d / 'tokenscope' / 'ledger.sqlite3').is_file() for _, d in sources.profile_dirs(home, only)):
        print(f'tokenscope: no ledger under {home} yet. Install and enable the plugin, restart Hermes, make one call; '
              'or pass --home <hermes home>.', file=sys.stderr)
    cfg = sources.load_config(home)
    cfg_mult = cfg.get('multipliers') if isinstance(cfg.get('multipliers'), dict) else {}
    cfg['routes'] = cfg.get('routes') if isinstance(cfg.get('routes'), dict) else {}
    mult = {**cfg_mult, **(getattr(args, 'multipliers', None) or {})}
    cfg['multipliers'] = mult
    since = now - args.days * 86400 if getattr(args, 'days', None) else None
    if args.command in ('today', 'week'):
        data = summary.build(home, only, 1 if args.command == 'today' else 7, now, calendar=args.calendar,
                             multipliers=getattr(args, 'multipliers', None) or None)
        text = summary.render(data, args.command)
    elif args.command == 'context':
        data = summary.context_meter(home, only)
        text = ('context: unknown (no ledger rows)' if data['pct'] is None else
                f"context {data['context_tokens']:,} / {data['cap']:,} ({data['pct']}%) {data['status']} "
                f"(profile {data['profile']}, session {data['session']})")
    elif args.command == 'tools':
        data = attrib.tools_report(_tool_results(args, home, only, since))
        text = '\n'.join([f"tool results: {data['tool_results']:,}; upper bound for "
                          f"{data['tool_results'] - data['bounded_results']:,}/{data['tool_results']:,} results; {data['note']}"] +
                         [f"cce calls: {data['cce_calls']:,} (terminal {data['cce_calls_terminal']:,}, mcp {data['cce_calls_mcp']:,})"] +
                         [f"{t['tool']:<28} calls {t['calls']:>6,}  result~{t['result_tokens']:>10,}  "
                          f"reread~{t['reread_tokens']:>13,}  max~{t['max_result_tokens']:,}" for t in data['tools']] +
                         ([data['terminal_note']] + [f"terminal:{t['family']:<19} calls {t['calls']:>6,}  result~{t['result_tokens']:>10,}  "
                                                      f"reread~{t['reread_tokens']:>13,}" for t in data['terminal_families']]
                          if args.terminal else []))
    elif args.command == 'whatif':
        from . import whatif

        data = whatif.whatif(sources.load_requests(home, only, since), sources.load_tool_results(home, only, since),
                             sources.load_sessions(home), args.days, multipliers=mult, summary=args.summary_tokens,
                             refetch=args.refetch, rewrite_base=args.rewrite_base)
        text = whatif.render(data)
    elif args.command == 'compress-audit':
        from . import compress

        data = compress.audit(sources.load_requests(home, only, since))
        text = compress.render(data)
    elif args.command in ('models', 'sessions', 'trend'):
        from . import breakdown as bd

        rows, meta = sources.load_requests(home, only, now - (args.days + 1) * 86400), sources.load_sessions(home)
        if args.command == 'models':
            data = bd.models_report([r for r in rows if r['started_at'] >= since], meta, mult)
        elif args.command == 'sessions':
            data = bd.sessions_report([r for r in rows if r['started_at'] >= since], meta, mult, args.top, args.tree)
        else:
            data = bd.trend_report(rows, meta, int(args.days), now, mult, args.local,
                                covered_from=sources.ledger_start(home, only))
        text = getattr(bd, f'render_{args.command}')(data)
    elif args.command == 'anomalies':
        from . import anomalies, gate, outcomes

        try:
            cfg = anomalies.load_config(home)
            tasks = outcomes.load_tasks(args.outcomes) if args.outcomes else None
        except (gate.ConfigError, outcomes.InputError) as e:
            print(f'tokenscope anomalies: config error: {e}', file=sys.stderr)
            return gate.CONFIG
        except RecursionError:  # exit 1 would read as an anomaly to cron
            print('tokenscope anomalies: config error: input nested too deeply', file=sys.stderr)
            return gate.CONFIG
        reach = anomalies.SEASONAL_WEEKS * 7 if args.seasonal else anomalies.BASELINE_DAYS
        rows = sources.load_requests(home, only, now - (args.days + reach + 2) * 86400)
        data = anomalies.report(rows, sources.load_sessions(home), now, args.days, mult, args.local,
                                covered_from=sources.ledger_start(home, only),
                                threshold=args.threshold or cfg.get('threshold', 3.5),
                                min_baseline=args.min_baseline or cfg.get('min_baseline'), recent_days=args.recent_days,
                                seasonal=args.seasonal, by_project=args.by_project, project_cfg=cfg, tasks=tasks,
                                include_projects=args.include_projects)
        print(json.dumps(data, indent=2) if args.json else anomalies.render(data))
        return 1 if args.fail_on_anomaly and anomalies.has_high(data) else 0
    elif args.command == 'latency':
        from . import latency

        data = latency.report(sources.load_latency_rows(home, only, now - args.days * 86400), sources.load_sessions(home),
                              args.by, mult, args.days)
        text = latency.render(data)
    elif args.command == 'projects':
        data = attrib.projects_report(sources.load_requests(home, only, since), sources.load_sessions(home),
                                      multipliers=mult)
        text = '\n'.join([f"weighted units ({data['label']}); model multipliers: {mult or 'none configured'}"] +
                         [f"{p['project']:<34} sessions {p['sessions']:>4}  raw {_num(p['raw_tokens']):>12}  "
                          f"weighted {_num(p['weighted']):>12}" + _left_out(p['unknown_usage_rows'])
                          for p in data['projects']] +
                         ([f"unmatched sessions: {data['unmatched_sessions']} (ledger rows whose session is not in any "
                           'state.db, so no project)'] if data['unmatched_sessions'] else []) + ['delegation trees (hub + children):'] +
                         [f"  tree {t['tree']}  sessions {t['sessions']}  weighted {_num(t['weighted'])}"
                          + _left_out(t['unknown_usage_rows']) for t in data['delegation_trees']])
    elif args.command == 'waste':
        rows = sources.load_requests(home, only, since, columns=attrib.WASTE_COLUMNS)
        if args.source == 'claude-code':  # request findings must describe the same source as the tool findings
            rows = [r for r in rows if r['profile'] == 'agent:claude-code']
        data = attrib.waste_report(rows, _tool_results(args, home, only, since, args.threshold),
                                   args.threshold)
        text = '\n'.join([f"{w['kind']}: {w['count']} x, {w['tokens']:,} tokens (est.), worst {w['worst']} -> {w['fix']}"
                          for w in data['findings']] + [data['heuristic_note']])
    else:
        limits = {k: v for k, v in (('5h', args.limit_5h), ('week', args.limit_week)) if v}
        data = attrib.windows_report(sources.load_requests(home, only, now - 7 * 86400), now, limits, multipliers=mult,
                                     meta=sources.load_sessions(home), route_limits=cfg.get('routes'))
        text = '\n'.join([f"weighted units ({data['label']}); reserve {data['interactive_reserve']:.0%} for interactive; "
                          'account not in ledgers, route = provider is the finest grain; limits from flags or limits.json, else unknown'] +
                         [f"{route}: {n} used {attrib.used_text(w)}{_left_out(w['unknown_usage_calls'])} limit {w['limit']} pct {attrib.pct_text(w, 'pct_of_limit')} peak {_num(w['peak_in_data'])}"
                          for route, ws in data['routes'].items() for n, w in ws.items()])
    print(json.dumps(data, indent=2) if args.json else text)
    return 0


def _export(args):
    import datetime
    import time

    from . import export, sources

    since = time.time() - args.days * 86400 if args.days else None
    if args.since:
        try:
            dt = datetime.datetime.fromisoformat(args.since)
        except ValueError:
            print(f'tokenscope: --since must be an ISO-8601 date or time, got {args.since!r}', file=sys.stderr)
            return 2
        since = (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp()
    rows = export.load_rows(sources.hermes_home(args.home), args.profile, since, args.all_outcomes)
    text = export.render(rows, args.format, args.include_session_ids)
    if not args.out:
        out = getattr(sys.stdout, 'buffer', None)
        if out is None:
            sys.stdout.write(text)
        else:  # UTF-8 bytes whatever the console codepage (a redirected Windows stdout is cp1252)
            sys.stdout.flush()
            out.write(text.encode('utf-8'))
            out.flush()
        return 0
    try:
        export.write_atomic(args.out, text, args.force)
    except FileExistsError:
        print(f'tokenscope: {args.out} exists; pass --force to overwrite', file=sys.stderr)
        return 2
    except OSError as exc:
        print(f'tokenscope: could not write {args.out}: {exc}', file=sys.stderr)
        return 2
    print(f'tokenscope: wrote {len(rows)} rows to {args.out}', file=sys.stderr)
    return 0


def _experiment(args, parser):
    import time

    from . import experiment as ex, sources

    try:
        if args.action == 'start':
            e = ex.start(args.store, args.name, args.lever, args.from_, args.profile, args.note, sources.hermes_home(args.home))
            print(json.dumps(e, indent=2) if args.json else f"recorded {e['name']}: {e['lever']} on {','.join(e['profiles'])} (config unchanged by tokenscope)")
        elif args.action == 'stop':
            e = ex.stop(args.store, args.name)
            print(f"stopped {e['name']}")
        elif args.action == 'list':
            exps = ex.load(args.store)
            print(json.dumps(exps, indent=2) if args.json else ex.render_list(exps))
        else:
            home, e = sources.hermes_home(args.home), ex.find(args.store, args.name)
            now = time.time()
            lo = ex.lower_bound(e, now)
            cfg = sources.load_config(home)
            tasks, why = ex.load_outcomes(home, args.results)
            r = ex.report(e, sources.load_requests(home, None, lo), sources.load_sessions(home),
                          cfg.get('multipliers') or {}, home, control=args.control, now=now, tasks=tasks, outcomes_reason=why)
            print(json.dumps(r, indent=2) if args.json else ex.render(r))
    except ValueError as error:
        parser.error(str(error))
    return 0


def _read_events(path):
    """[(line number, event or error reason)] from NDJSON or one (possibly multi-line) JSON object. OSError and
    UnicodeDecodeError propagate: the caller treats them as unreadable input."""
    text = sys.stdin.read() if path in (None, '-') else Path(path).read_text(encoding='utf-8')
    text = text.removeprefix('\ufeff')  # a BOM (common from Windows tools) is not part of line 1
    try:
        whole = json.loads(text)
    except (ValueError, RecursionError):
        whole = None
    if type(whole) is dict:
        return [(1, whole)]
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                out.append((n, json.loads(line)))
            except (ValueError, RecursionError):
                out.append((n, ValueError('invalid JSON')))
    return out


def _record(args):
    """Exit 0 all ok, 1 some rejected, 2 ledger not writable, 3 unreadable input. Prints counts and reasons only."""
    from . import sdk

    if args.file in (None, '-') and (sys.stdin is None or sys.stdin.isatty()):
        print('tokenscope record: give a file, or pipe events on stdin', file=sys.stderr)
        return 3
    try:
        items = _read_events(args.file)
    except (OSError, UnicodeDecodeError) as exc:
        print(f'tokenscope record: cannot read input: {type(exc).__name__}', file=sys.stderr)
        return 3
    events = [e for _, e in items if not isinstance(e, ValueError)]
    lines = [n for n, e in items if not isinstance(e, ValueError)]
    rejected = [(n, str(e)) for n, e in items if isinstance(e, ValueError)]
    try:
        if args.dry_run:
            written, bad = 0, []
            for i, event in enumerate(events):
                try:
                    sdk.validate(event)
                except ValueError as exc:
                    bad.append((i, str(exc)))
        else:
            written, bad = sdk.record_many(events, args.home)
    except (OSError, sqlite3.Error) as exc:
        print(f'tokenscope record: could not write ledger: {type(exc).__name__}', file=sys.stderr)
        return 2
    except ValueError as exc:  # an invalid TOKENSCOPE_MAX_BYTES / TOKENSCOPE_RETENTION_SECONDS setting
        print(f'tokenscope record: {exc}', file=sys.stderr)
        return 3
    rejected = sorted(rejected + [(lines[i], reason) for i, reason in bad])
    valid = len(events) - len(bad)
    print(f"{'valid' if args.dry_run else 'written'} {valid if args.dry_run else written}, "
          f"duplicates {0 if args.dry_run else valid - written}, rejected {len(rejected)}")
    for n, reason in rejected[:5]:
        print(f'  line {n}: {reason}')
    if len(rejected) > 5:
        print(f'  ... {len(rejected) - 5} more')
    return int(bool(rejected))


def _positive(text):
    try:
        value = float(text)
    except ValueError:
        value = 0
    if not (value >= 1 and math.isfinite(value)):  # inf would pass `>= 1` and crash later
        raise argparse.ArgumentTypeError('must be a finite number >= 1')
    return value


def _unit(text):
    try:
        value = float(text)
    except ValueError:
        value = -1
    if not 0 <= value <= 1:  # also rejects nan and inf
        raise argparse.ArgumentTypeError('must be a number in [0, 1]')
    return value


def _positive_int(text):
    value = _positive(text)
    if not math.isfinite(value) or value != int(value):
        raise argparse.ArgumentTypeError('must be an integer >= 1')
    return int(value)


def _days_arg(text):
    value = _positive_int(text)
    if value > 90:
        raise argparse.ArgumentTypeError('must be an integer 1-90')
    return value


def _port(text):
    if not (text.isascii() and text.isdigit() and int(text) <= 65535):
        raise argparse.ArgumentTypeError('must be an integer 0-65535')
    return int(text)


def _group_by(text):
    from .core import identifier

    if text in ('model', 'profile', 'kind') or (text.startswith('label:') and identifier(text[6:])):
        return text
    raise argparse.ArgumentTypeError('must be model, profile, kind or label:KEY')


def _num_map(text, allowed=None):
    try:
        value = json.loads(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f'invalid JSON: {e}')
    if not isinstance(value, dict) or any(
            not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v < 0
            for v in value.values()):
        raise argparse.ArgumentTypeError('expected a JSON object of string -> finite number >= 0')
    if allowed is not None and set(value) - set(allowed):
        raise argparse.ArgumentTypeError(f'unknown keys: {sorted(set(value) - set(allowed))}')
    return value


def _weights(text):
    return _num_map(text, DEFAULT_WEIGHTS)


def _diagnose_weights(text):  # also `cache_write_1h`, which only --ttl-split uses
    return _num_map(text, {**DEFAULT_WEIGHTS, 'cache_write_1h': TTL_1H_WEIGHT})


def _alert(args):
    """Read or write <hermes root>/tokenscope/alert-settings.json (the main chat's profile). Never touches config.yaml."""
    from .alert import SETTINGS, settings
    from .sources import hermes_home

    data_dir = hermes_home(args.home) / 'tokenscope'
    path = data_dir / SETTINGS
    sizes = {k: getattr(args, k) for k in ('cap', 'soon', 'now') if getattr(args, k) is not None}
    if args.state != 'status' or args.auto_file or sizes:
        try:
            current = json.loads(path.read_text(encoding='utf-8'))
            current = current if type(current) is dict else {}
        except (OSError, ValueError):
            current = {}
        if args.state != 'status':
            current['enabled'] = args.state == 'on'
        if args.auto_file:
            current['auto_file'] = args.auto_file == 'on'
        merged = {**settings(data_dir), **sizes}
        if not merged['soon'] < merged['now']:
            print(f"tokenscope: --soon ({merged['soon']}) must be below --now ({merged['now']})", file=sys.stderr)
            return 2
        current.update(sizes)
        tmp = path.with_name(f'{SETTINGS}.{os.getpid()}.{os.urandom(4).hex()}.tmp')
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(current, indent=2), encoding='utf-8')
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            print(f'tokenscope: could not write {path}: {exc}', file=sys.stderr)
            return 2
    print(json.dumps({'settings_file': str(path), **settings(data_dir)}, indent=2))
    return 0


def _num(v):
    return 'unknown' if v is None else f'{v:,}'


def _left_out(n):
    return f' ({n:,} calls with unknown usage left out)' if n else ''


# The PyPI distribution is `tokenscope-ai` (`tokenscope` on PyPI is an unrelated project); Git installs made before
# 0.8.1 carry the old distribution name. The import package and the CLI are `tokenscope` either way.
DISTRIBUTIONS = ('tokenscope-ai', 'tokenscope')


def installed_version():
    """Version of the installed distribution that owns this package, or None.

    A distribution counts only if its recorded files include `tokenscope/__init__.py` and that file sits exactly where
    this module lives, so an unrelated package that happens to be called `tokenscope` in the same environment is never
    reported. An editable install records no package files, so it falls back to plugin.yaml in `_version()`.
    """
    try:
        from importlib import metadata
    except ImportError:
        return None
    here = Path(__file__).resolve().parent
    for name in DISTRIBUTIONS:
        try:
            dist = metadata.distribution(name)
            if not any(str(f).replace('\\', '/') == 'tokenscope/__init__.py' for f in dist.files or ()):
                continue
            if Path(str(dist.locate_file('tokenscope/__init__.py'))).resolve().parent == here:
                return dist.version
        except (metadata.PackageNotFoundError, OSError, RuntimeError, TypeError, ValueError):
            continue
    return None


def _version():
    """Installed package version, or the version: line of plugin.yaml beside the package.

    A Hermes plugin folder (and an editable checkout) is not an installed distribution owning this file, so the
    manifest is the source there.
    """
    found = installed_version()
    if found:
        return found
    manifest = Path(__file__).resolve().parent.parent / 'plugin.yaml'
    try:
        for line in manifest.read_text(encoding='utf-8').splitlines():
            if line.startswith('version:'):
                return line.split(':', 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return 'unknown'


def build_parser():
    parser = argparse.ArgumentParser(prog='tokenscope')
    parser.add_argument('--db', type=Path, help='override profile ledger path')
    parser.add_argument('--version', action='version', version=f'tokenscope {_version()}')
    commands = parser.add_subparsers(dest='command', required=True)
    for name, help_text in (
        ('stats', 'summarize recorded token usage'),
        ('status', 'show ledger and observer status'),
        ('doctor', 'check ledger integrity and journal mode'),
    ):
        commands.add_parser(name, help=help_text)
    al = commands.add_parser('alert', help='show or switch the context-cost alert for the main chat (on/off/status)')
    al.add_argument('state', nargs='?', choices=('on', 'off', 'status'), default='status')
    al.add_argument('--auto-file', choices=('on', 'off'),
                    help="also write a git-facts file (.hermes-handoff/auto-*.md) into the chat folder at 'now' (default off)")
    for flag, what in (('--cap', 'context size the meter treats as 100%% (default 160000)'),
                       ('--soon', "prompt tokens for the 'hand off soon' note (default 120000)"),
                       ('--now', "prompt tokens for the 'hand off now' note (default 150000)")):
        al.add_argument(flag, type=_positive_int, help=what)
    al.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    hp = commands.add_parser('handoff', help='write deterministic <cwd>/.hermes-handoff/auto-<ts>.md (no model)')
    hp.add_argument('--cwd', type=Path, required=True)
    ctx = commands.add_parser('context', help='last-call context size vs the meter cap (default 160K; see `alert --cap`) or `context inspect`')
    ctx.add_argument('--json', action='store_true')
    ctx.add_argument('--profile', action='append', help='only these profiles (default: all)')
    ctx.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    ctx.add_subparsers(dest='action').add_parser('inspect')
    for name, help_ in (('tools', 'tool/MCP result size and re-read cost'), ('projects', 'cost per project and delegation tree'),
                        ('waste', 'repeated reads, oversized results, idle cache rebuilds'),
                        ('windows', 'weighted use in rolling 5h / weekly windows'),
                        ('compress-audit', 'measured compression events per profile (read-only)'),
                        ('whatif', 'offline counterfactual simulation of re-read policies'),
                        ('models', 'per-model calls, tokens, cache share, latency'),
                        ('sessions', 'top sessions by weighted units'), ('trend', 'daily calls and weighted units'),
                        ('anomalies', 'days and sessions unusual against a trailing baseline'),
                        ('latency', 'time to first chunk, output tokens/s and duration of main calls'),
                        ('today', 'last-24h summary'), ('week', 'last-7d summary')):
        sub = commands.add_parser(name, help=help_)
        sub.add_argument('--json', action='store_true')
        sub.add_argument('--profile', action='append', help='only these profiles (default: all)')
        sub.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
        if name in ('today', 'week'):
            sub.add_argument('--calendar', action='store_true', help='local calendar day / Mon-start week so far (default: rolling)')
        if name in ('projects', 'windows', 'today', 'week', 'whatif', 'models', 'sessions', 'trend', 'anomalies', 'latency'):
            sub.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}')
        if name in ('tools', 'waste'):
            sub.add_argument('--source', choices=('hermes', 'claude-code', 'all'), default='hermes',
                             help='Hermes state.db (default), Claude Code (transcripts + the claude-code ledger, run `ingest claude-code` first), or both')
            sub.add_argument('--claude-dir', type=Path, help='Claude Code transcripts (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
        if name == 'tools':
            sub.add_argument('--terminal', action='store_true', help='also list terminal calls by command family')
        if name in ('tools', 'projects', 'waste', 'compress-audit'):
            sub.add_argument('--days', type=_positive, help='only the last N days (default: all time)')
        if name == 'latency':
            sub.add_argument('--days', type=_positive_int, default=7, help='last N days (default 7)')
            sub.add_argument('--by', choices=('model', 'provider', 'profile'), default='model', help='group by (default model)')
        if name in ('models', 'sessions', 'trend'):
            sub.add_argument('--days', type=_positive_int, default=14 if name == 'trend' else 7,
                             help=f"last N days (default {14 if name == 'trend' else 7})")
        if name == 'sessions':
            sub.add_argument('--top', type=_positive_int, default=10, help='how many sessions (default 10)')
            sub.add_argument('--tree', action='store_true', help='group delegated children under their root session')
        if name == 'anomalies':
            sub.add_argument('--days', type=_positive_int, default=28, help='days to check (default 28)')
            sub.add_argument('--threshold', type=_positive, help='flag at |modified z| >= this (default 3.5, or anomalies.json)')
            sub.add_argument('--min-baseline', type=_positive_int,
                             help='baseline values needed to score (default 7; 4 with --seasonal; or anomalies.json)')
            sub.add_argument('--seasonal', action='store_true', help='baseline = same weekday over the previous 8 weeks')
            sub.add_argument('--by-project', action='store_true', help='also score daily weighted units per project against its own baseline')
            sub.add_argument('--include-projects', action='store_true', help='show project names (default: 8-character hashes)')
            sub.add_argument('--outcomes', type=Path, action='append',
                             help='result file (as for `outcomes`, repeatable): pass rate on flagged days vs baseline days')
            sub.add_argument('--recent-days', type=_positive_int, default=7, help='sessions active in the last N days (default 7)')
            sub.add_argument('--fail-on-anomaly', action='store_true', help='exit 1 when a HIGH anomaly is flagged (for cron)')
        if name in ('trend', 'anomalies'):
            sub.add_argument('--local', action='store_true', help='local-time days (default UTC)')
        if name == 'whatif':
            sub.add_argument('--days', type=_positive, default=14, help='last N days (default 14)')
            sub.add_argument('--summary-tokens', type=_positive_int, default=4000, help='assumed compression summary size')
            sub.add_argument('--rewrite-base', action='store_true', help='pessimistic: compression also rewrites the base prompt cache')
            sub.add_argument('--refetch', type=_unit, default=0.10, help='share of clipped/masked tokens fetched again once (0..1)')
        if name == 'waste':
            sub.add_argument('--threshold', type=_positive_int, default=20_000, help='large-result threshold in tokens')
        if name == 'windows':
            sub.add_argument('--limit-5h', type=_positive_int, help='weighted units allowed per 5h (unknown if omitted)')
            sub.add_argument('--limit-week', type=_positive_int, help='weighted units allowed per week (unknown if omitted)')
    pf = commands.add_parser('profile', help='profiler report: where the agent context went, repeated reads, costly sessions (read-only)')
    pf.add_argument('--days', type=_positive, default=7, help='last N days (default 7)')
    pf.add_argument('--session', help='per-call timeline of one session (id or 8-character hash prefix)')
    pf.add_argument('--top', type=_positive_int, default=5, help='rows per section (default 5)')
    pf.add_argument('--results', type=Path, action='append', help='outcome result file (repeatable); default: the outcome store')
    pf.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}')
    pf.add_argument('--json', action='store_true')
    pf.add_argument('--profile', action='append', help='only these profiles (default: all)')
    pf.add_argument('--source', choices=('hermes', 'claude-code', 'all'), default='hermes',
                    help='tool results from Hermes state.db (default), Claude Code transcripts, or both; '
                         'claude-code also limits usage to agent:claude-code')
    pf.add_argument('--claude-dir', type=Path, help='Claude Code transcripts (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
    pf.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    op = commands.add_parser('optimise', aliases=['optimize'],
                             help='evidence-based recommendations: what to change, why, and how to verify it (read-only)')
    op.add_argument('--days', type=_positive, default=7, help='last N days (default 7)')
    op.add_argument('--top', type=_positive_int, default=5, help='findings shown (default 5; --all for every one)')
    op.add_argument('--all', action='store_true', help='show every finding')
    op.add_argument('--explain', metavar='ID', help='full evidence, risks and verification plan for one finding (id or rule, e.g. R03)')
    op.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}')
    op.add_argument('--json', action='store_true', help='tokenscope.recommendations.v1 JSON (schemas/recommendations.json)')
    op.add_argument('--profile', action='append', help='only these profiles (default: all)')
    op.add_argument('--project', metavar='NAME', help='only this project (a directory base name, as `tokenscope projects` lists it); '
                                                       'work whose project is not recorded is reported as unallocated, never assigned')
    op.add_argument('--source', choices=('hermes', 'claude-code', 'all'), default='all',
                    help='tool results from Hermes state.db, Claude Code transcripts, or both (default: all; a source '
                         'that is not installed adds nothing)')
    op.add_argument('--claude-dir', type=Path, help='Claude Code transcripts (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
    op.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    dm = commands.add_parser('demo', help='write a deterministic, clearly synthetic Hermes home (for screenshots, docs, tests)')
    dm.add_argument('--out', type=Path, required=True, help='directory to write (must be empty, or a previous demo with --force)')
    dm.add_argument('--seed', type=int, default=7)
    dm.add_argument('--days', type=_positive_int, default=5, help='days of data (default 5)')
    dm.add_argument('--anchor', choices=('now', 'fixed'), default='now',
                    help='now: data ends at the current time (default); fixed: a constant epoch, byte-reproducible')
    dm.add_argument('--now', type=float, help='explicit end-of-data epoch (overrides --anchor)')
    dm.add_argument('--force', action='store_true', help='replace a previous demo directory')
    ex = commands.add_parser('export', help='offline export of ledger rows: csv, jsonl or OTLP/JSON (OTel GenAI spans)')
    ex.add_argument('--format', choices=('csv', 'jsonl', 'otlp-json'), required=True)
    ex.add_argument('--out', type=Path, help='write here atomically (default: stdout)')
    ex.add_argument('--force', action='store_true', help='overwrite --out if it exists')
    when = ex.add_mutually_exclusive_group()
    when.add_argument('--days', type=_positive, help='only the last N days')
    when.add_argument('--since', help='only calls started at or after this ISO-8601 time (naive = UTC)')
    ex.add_argument('--profile', action='append', help='only these profiles (default: all)')
    ex.add_argument('--home', type=Path, help='Hermes home (default: as for the report commands)')
    ex.add_argument('--include-session-ids', action='store_true', help='export raw event/session/turn ids (default: short hashes)')
    ex.add_argument('--all-outcomes', action='store_true', help='include failed calls (default: successful only)')
    rp = commands.add_parser('report', help='one self-contained offline HTML report (no JavaScript, no external requests)')
    dest = rp.add_mutually_exclusive_group()
    dest.add_argument('--out', type=Path, help='write the HTML here (atomic; refuses to overwrite without --force)')
    dest.add_argument('--stdout', action='store_true', help='write UTF-8 HTML to stdout instead of --out')
    rp.add_argument('--force', action='store_true', help='overwrite --out if it exists')
    rp.add_argument('--days', type=_positive_int, default=14, help='last N days (default 14, at most 366)')
    rp.add_argument('--profile', action='append', help='only these profiles (default: all)')
    rp.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    rp.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}')
    rp.add_argument('--include-session-ids', action='store_true', help='show full session ids (default: 8-character hashes)')
    rp.add_argument('--include-projects', action='store_true', help='show project names (default: project 1..n)')
    xp = commands.add_parser('experiment', help='record a lever change and compare before/after (association, not proof)')
    xp.add_argument('--store', type=Path, default=None, help='experiments.json (default ~/Documents/TokenScope-Reports/experiments.json)')
    xp.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    xa = xp.add_subparsers(dest='action', required=True)
    x = xa.add_parser('start', help='record that a lever was changed (tokenscope never edits config)')
    x.add_argument('name')
    x.add_argument('--lever', required=True, help='config key, optionally =expected value (e.g. idle_compact_after_seconds=3600)')
    x.add_argument('--from', dest='from_', required=True, help='ISO-8601 time (naive = local) or now')
    x.add_argument('--profile', action='append', help='affected profile (repeatable; default: default)')
    x.add_argument('--note')
    x.add_argument('--json', action='store_true')
    xa.add_parser('stop').add_argument('name')
    xa.add_parser('list').add_argument('--json', action='store_true')
    x = xa.add_parser('report')
    x.add_argument('name')
    x.add_argument('--json', action='store_true')
    x.add_argument('--control', help='unaffected profile for the neutral-control check (default: busiest other profile)')
    x.add_argument('--results', type=Path, action='append',
                   help='outcome result file for the quality guard (repeatable); default: the outcome store')
    task = commands.add_parser('task', help='inspect or export requests for a task')
    task_commands = task.add_subparsers(dest='action', required=True)
    for action in ('inspect', 'export'):
        select = task_commands.add_parser(action).add_mutually_exclusive_group(required=True)
        select.add_argument('task_id', nargs='?')
        select.add_argument('--unallocated', action='store_true')
    dg = commands.add_parser('diagnose', help='weighted proxy, context growth and cache-rebuild diagnostics')
    dg.add_argument('--state-db', type=Path, help='Hermes state.db (read-only) to resolve missing model names')
    dg.add_argument('--weights', type=_diagnose_weights, default={},
                    help='JSON overrides, e.g. {"output": 4}; with --ttl-split also {"cache_write_1h": 2.0}')
    dg.add_argument('--ttl-split', action='store_true',
                    help='weigh 1h cache writes at 2.0 (5m at the cache_write weight) where the ledger has the split; default is flat')
    dg.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}')
    dg.add_argument('--cap', type=int, default=200_000, help='flag sessions above this context with no compression')
    dg.add_argument('--rebuild-min', type=int, default=30_000, help='cache-write tokens that count as a rebuild')
    cb = commands.add_parser('cachebust', help='name the segment behind each cache rebuild; on/off opts in to the hook')
    cb.add_argument('action', nargs='?', choices=('report', 'on', 'off', 'status'), default='report')
    cb.add_argument('--json', action='store_true')
    cb.add_argument('--ttl', type=_positive, default=300,
                    help='cache lifetime in seconds when a request carried no cache marker (default 300)')
    cb.add_argument('--min-lost', type=_positive_int, default=1024,
                    help='previously cached tokens a call must fail to read to count as a bust (default 1024)')
    ck = commands.add_parser('check', help='budget gate for CI/cron: exit 0 ok, 1 breach, 3 config error, 4 unknown with --strict')
    ck.add_argument('--json', action='store_true')
    ck.add_argument('--strict', action='store_true', help='exit 4 when nothing breached but a rule is unknown')
    ck.add_argument('--context-max-age-hours', type=_positive, default=24,
                    help='context rule is unknown when the latest main call is older than this (default 24)')
    ck.add_argument('--profile', action='append', help='only these profiles (default: all)')
    ck.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    for flag, what in (('max-5h', 'weighted units per rolling 5h'), ('max-day', 'weighted units per rolling day'),
                       ('max-week', 'weighted units per rolling week'), ('max-context-pct', 'context %% of the meter cap'),
                       ('max-rebuilds-per-day', 'cache rebuilds (>=30K cache-write tokens) per day'),
                       ('max-waste-per-day', 'waste tokens per day')):
        ck.add_argument('--' + flag, help=f'{what}; overrides <home>/tokenscope/budgets.json')
    bg = commands.add_parser('budgets', help='suggest a budgets.json for `check` from your own history, or show the current one')
    bg.add_argument('action', choices=('suggest', 'show'))
    bg.add_argument('--days', type=_positive_int, default=28, help='suggest: history window in days (default 28)')
    bg.add_argument('--percentile', type=_positive, default=95, help='suggest: percentile of observed periods, <= 100 (default 95)')
    bg.add_argument('--headroom', type=_positive, default=1.2, help='suggest: multiplier on that percentile (default 1.2)')
    bg.add_argument('--write', action='store_true',
                    help='suggest: write <home>/tokenscope/budgets.json (the ONLY write; explicit opt-in; exit 2 if it exists)')
    bg.add_argument('--force', action='store_true', help='suggest --write: overwrite an existing budgets.json')
    bg.add_argument('--json', action='store_true')
    bg.add_argument('--profile', action='append', help='only these profiles (default: all)')
    bg.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    oc = commands.add_parser('outcomes', help='join pass/fail results (jsonl, junit, promptfoo) to weighted cost per verified success')
    oc.add_argument('--results', type=Path, action='append', help='result file (repeatable); default: the outcome store written by `tokenscope outcome`')
    oc.add_argument('--baseline', type=Path, action='append', help='second result set for a paired comparison (repeatable)')
    oc.add_argument('--format', choices=('auto', 'jsonl', 'junit', 'promptfoo'), default='auto')
    oc.add_argument('--seed', type=int, default=0, help='bootstrap seed (default 0)')
    oc.add_argument('--resamples', type=_positive_int, default=2000, help='bootstrap resamples (default 2000)')
    oc.add_argument('--json', action='store_true')
    oc.add_argument('--since', type=_positive, metavar='DAYS', help='store only: rows recorded in the last DAYS days')
    oc.add_argument('--group-by', type=_group_by, metavar='model|profile|kind|label:KEY', help='per-group blocks (see docs/outcomes.md)')
    oc.add_argument('--profile', action='append', help='only these profiles for time-window joins; session joins always follow delegation across profiles (default: all)')
    oc.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    cf = commands.add_parser('counterfactual', help='estimate what the recorded tasks would have cost on another model, with the quality evidence beside it')
    cf.add_argument('--to', action='append', metavar='MODEL', help='target model (repeatable; substring of its name, needs a multiplier); default: every model seen')
    cf.add_argument('--from', dest='from_', metavar='MODEL', help='base: tasks dominated by this model (default: every task not dominated by the target)')
    cf.add_argument('--results', type=Path, action='append', help='result file (repeatable); default: the outcome store written by `tokenscope outcome`')
    cf.add_argument('--format', choices=('auto', 'jsonl', 'junit', 'promptfoo'), default='auto')
    cf.add_argument('--since', type=_positive, metavar='DAYS', help='store only: rows recorded in the last DAYS days')
    cf.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"opus": 1.67}; the target must have one')
    cf.add_argument('--token-ratio', default='0.75,1.25', metavar='LOW,HIGH', help='sensitivity band on token volume on the target (default 0.75,1.25; an assumption)')
    cf.add_argument('--strata', metavar='KEY', help='outcome label to stratify by: compare pass rates within each value (task type, task id), re-weighted to the base tasks')
    cf.add_argument('--min-stratum', type=_positive_int, default=5, help='target tasks a stratum needs to count (default 5)')
    cf.add_argument('--quality-target', type=_unit, help='pass rate a target must clearly reach (lower end of its 95%% interval) to be called meeting it')
    cf.add_argument('--seed', type=int, default=0, help='bootstrap seed (default 0)')
    cf.add_argument('--resamples', type=_positive_int, default=2000, help='bootstrap resamples (default 2000)')
    cf.add_argument('--json', action='store_true')
    cf.add_argument('--profile', action='append', help='only these profiles for time-window joins (default: all)')
    cf.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    rt = commands.add_parser('route', help='offline routing-policy simulation over recorded traffic (never routes anything)').add_subparsers(dest='route', required=True)
    rs = rt.add_parser('simulate', help='replay recorded calls through a JSON routing policy; cost change with the quality evidence beside it')
    rs.add_argument('policy', type=Path, help='policy JSON: {"rules": [{"id", "when": {...}, "route_to": MODEL}], "default": MODEL|null}')
    rs.add_argument('--days', type=_positive, default=14, help='price calls from the last N days (default 14)')
    rs.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {"haiku": 0.3}; every routed model needs one')
    rs.add_argument('--token-ratio', default='0.75,1.25', metavar='LOW,HIGH', help='sensitivity band on token volume on the target (default 0.75,1.25; an assumption)')
    rs.add_argument('--no-switch-penalty', action='store_true', help='do not charge cache reads as writes when a session changes model')
    rs.add_argument('--results', type=Path, action='append', help='outcome result file (repeatable); default: the outcome store')
    rs.add_argument('--format', choices=('auto', 'jsonl', 'junit', 'promptfoo'), default='auto')
    rs.add_argument('--since', type=_positive, metavar='DAYS', help='store only: rows recorded in the last DAYS days')
    rs.add_argument('--quality-target', type=_unit, help='pass rate each target model must clearly reach before the policy counts as verified')
    rs.add_argument('--json', action='store_true')
    rs.add_argument('--profile', action='append', help='only these profiles (default: all)')
    rs.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    rr = rt.add_parser('recommend', help='search for a routing policy that lowers simulated cost while recorded quality clears a target (offline; applies nothing)')
    rr.add_argument('--quality-target', type=_unit, required=True, help='pass rate (lower Wilson bound) each target model must reach to be admissible')
    rr.add_argument('--to', action='append', help='target model (repeatable); default: every model with a multiplier below the highest recorded one')
    rr.add_argument('--days', type=_positive, default=14, help='price calls from the last N days (default 14)')
    rr.add_argument('--holdout-days', type=_positive, help='choose on the window before the last N days, then report the last N days out-of-sample')
    rr.add_argument('--max-candidates', type=_positive_int, default=200, help='cap on single-rule candidates (default 200)')
    rr.add_argument('--top', type=_positive_int, default=10, help='single-rule candidates to list (default 10)')
    rr.add_argument('--write', type=Path, metavar='FILE', help='write the recommended policy JSON (loadable by route simulate)')
    rr.add_argument('--force', action='store_true', help='overwrite an existing --write file')
    rr.add_argument('--multipliers', type=_num_map, default={}, help='JSON model-substring multipliers, e.g. {\"haiku\": 0.3}')
    rr.add_argument('--token-ratio', default='0.75,1.25', metavar='LOW,HIGH', help='sensitivity band on token volume on the target (default 0.75,1.25; an assumption)')
    rr.add_argument('--no-switch-penalty', action='store_true', help='do not charge cache reads as writes when a session changes model')
    rr.add_argument('--results', type=Path, action='append', help='outcome result file (repeatable); default: the outcome store')
    rr.add_argument('--format', choices=('auto', 'jsonl', 'junit', 'promptfoo'), default='auto')
    rr.add_argument('--since', type=_positive, metavar='DAYS', help='store only: rows recorded in the last DAYS days')
    rr.add_argument('--json', action='store_true')
    rr.add_argument('--profile', action='append', help='only these profiles (default: all)')
    rr.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    cs = commands.add_parser('cache-sim', help='offline semantic-cache simulation: redundant traffic, what a cache would have saved, cost of wrong hits (builds no cache)')
    cs.add_argument('--days', type=_positive, default=30, help='turns from the last N days (default 30)')
    cs.add_argument('--thresholds', default='1.0,0.9,0.8,0.7', metavar='LIST', help='comma list of similarity thresholds in (0, 1]; 1.0 = exact only (default 1.0,0.9,0.8,0.7)')
    cs.add_argument('--ttl-hours', default='168', help='a match must be at most this old (default 168; an assumption)')
    cs.add_argument('--include-followups', action='store_true', help='also simulate turns that are not the first of their session (their answer depends on history)')
    cs.add_argument('--include-tool-turns', action='store_true', help='also simulate turns where the assistant called tools')
    cs.add_argument('--answer-agree', default='0.5', help='headline cut-off in [0, 1]: recorded answers with word-set Jaccard below it count as a wrong hit (default 0.5; 0.3 and 0.7 are always reported too)')
    cs.add_argument('--json', action='store_true')
    cs.add_argument('--profile', action='append', help='only these profiles (default: all)')
    cs.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    ot = commands.add_parser('outcome', help='record outcomes (tests, exit codes, reviews) in the outcome store').add_subparsers(
        dest='outcome', required=True)
    for name, hlp in (('record', 'append one outcome to <home>/tokenscope/outcomes.jsonl'),
                      ('run', 'run a command and record whether it exited 0 (time-window join: may include concurrent work)')):
        o = ot.add_parser(name, help=hlp)
        o.add_argument('--id', required=name == 'record', help='task id' + ('' if name == 'record' else ' (default run-<UTC time>-<8 hex>)'))
        o.add_argument('--kind', default='exit' if name == 'run' else None, help='test|exit|review|user|eval')
        o.add_argument('--label', action='append', metavar='KEY=VALUE', help='identifier labels, max 16 (repeatable)')
        o.add_argument('--session', help='Hermes session id to join to')
        o.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
        if name == 'record':
            g = o.add_mutually_exclusive_group(required=True)
            g.add_argument('--passed', dest='passed', action='store_true')
            g.add_argument('--failed', dest='passed', action='store_false')
            o.add_argument('--score', help='quality score in [0, 1]')
            o.add_argument('--start', help='window start (epoch or ISO-8601) instead of --session')
            o.add_argument('--end', help='window end')
        o.add_argument('--replace', action='store_true', help='overwrite an existing id (exit 2 without it)')
        if name == 'run':
            o.add_argument('cmd', nargs=argparse.REMAINDER, help='-- CMD [ARGS...]')
    rc = commands.add_parser('record', help='record tokenscope.usage.v1 events (NDJSON or one JSON object) from any agent')
    rc.add_argument('file', nargs='?', help='file of events, or - / omitted for stdin')
    rc.add_argument('--dry-run', action='store_true', help='validate only; write nothing')
    rc.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    ev = commands.add_parser('eval', help='regression eval harness: run a task suite, compare two runs (exit 1 on regression)').add_subparsers(
        dest='eval', required=True)
    x = ev.add_parser('run', help='run a suite file; records outcomes and a manifest under <home>/tokenscope/eval')
    x.add_argument('suite', type=Path)
    x.add_argument('--label', help='configuration label (default: config.label of the suite)')
    x.add_argument('--run-id', help='run id (default <UTC time>-<6 hex>)')
    x.add_argument('--show-output', action='store_true', help='let child stdout/stderr through (never stored either way)')
    x = ev.add_parser('compare', help='BASE and HEAD are run ids or manifest paths: exit 0 ok, 1 regression, 3 error, 4 inconclusive with --strict')
    x.add_argument('base')
    x.add_argument('head')
    x.add_argument('--strict', action='store_true', help='exit 4 when nothing regressed but a metric is inconclusive')
    x.add_argument('--allow-suite-change', action='store_true', help='compare runs whose suite hashes differ')
    ev.add_parser('list', help='eval runs: suite, label, attempts, passes')
    for x in ev.choices.values():
        x.add_argument('--json', action='store_true')
        x.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    ce = commands.add_parser('compress-experiment', help='paired, order-balanced context-compression quality experiment over eval (spends quota on run)').add_subparsers(
        dest='compress', required=True)
    x = ce.add_parser('plan', help='print the arm/block schedule and attempt counts; runs nothing')
    x.add_argument('file', type=Path)
    x = ce.add_parser('run', help='run the schedule through the eval harness (exit 3 without --confirm-spend when any task calls a model)')
    x.add_argument('file', type=Path)
    x.add_argument('--confirm-spend', action='store_true', help='acknowledge that LLM attempts spend model quota')
    x.add_argument('--restart', action='store_true', help='start a new generation of run ids (needs --force when manifests exist)')
    x.add_argument('--force', action='store_true')
    x.add_argument('--show-output', action='store_true', help='let child stdout/stderr through (never stored either way)')
    x = ce.add_parser('report', help='per task type: quality and cost per arm, paired differences against the baseline, verdicts')
    x.add_argument('experiment', help='experiment id')
    x.add_argument('--resamples', type=int, default=2000)
    x.add_argument('--seed', type=int, default=0)
    ce.add_parser('list', help='experiments under the home with status')
    for x in ce.choices.values():
        x.add_argument('--json', action='store_true')
        x.add_argument('--home', type=Path, help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')
    home_help = 'Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)'
    ig = commands.add_parser('ingest', help='ingest usage from other tools (OTLP, Claude Code, Codex) into agent ledgers').add_subparsers(dest='source', required=True)
    io_ = ig.add_parser('otlp', help='OTLP/JSON traces (GenAI spans) or logs (Claude Code events), one document or NDJSON')
    io_.add_argument('file', nargs='?', help='OTLP/JSON file, or - / omitted for stdin')
    io_.add_argument('--agent', help='agent name (default: claude-code for Claude Code events, else the resource service.name)')
    io_.add_argument('--dry-run', action='store_true', help='map and validate only; write nothing')
    io_.add_argument('--json', action='store_true', help='print the counts as JSON')
    io_.add_argument('--home', type=Path, help=home_help)
    rv = commands.add_parser('otlp-receiver', help='opt-in loopback OTLP/JSON receiver (foreground; Ctrl-C stops)')
    rv.add_argument('--port', type=_port, default=4318, metavar='PORT', help='default 4318')
    rv.add_argument('--host', default='127.0.0.1', help='127.0.0.1 (default), ::1 or localhost; anything else is refused')
    rv.add_argument('--agent', help='agent name (default: claude-code for Claude Code events, else the resource service.name)')
    rv.add_argument('--max-bytes', type=_positive_int, default=4 * 1024 * 1024, help='largest request body (default 4 MiB)')
    rv.add_argument('--home', type=Path, help=home_help)
    cc = ig.add_parser('claude-code', help='Claude Code transcripts (read-only) as agent claude-code')
    cc.add_argument('--claude-dir', type=Path, help='transcripts dir (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
    cc.add_argument('--since', type=_positive, help='only calls from the last N days (default: everything on disk)')
    cc.add_argument('--dry-run', action='store_true', help='map and validate only; write nothing')
    cc.add_argument('--json', action='store_true', help='print the counts as JSON')
    cc.add_argument('--home', type=Path, help=home_help)
    cx = ig.add_parser('codex', help='OpenAI Codex sessions (read-only) as agent codex')
    cx.add_argument('--codex-dir', type=Path, help='Codex home (default: $CODEX_HOME, else ~/.codex)')
    cx.add_argument('--since', type=_positive, help='only calls from the last N days (default: everything on disk)')
    cx.add_argument('--dry-run', action='store_true', help='map and validate only; write nothing')
    cx.add_argument('--full', action='store_true', help='ignore the checkpoint and re-read every file')
    cx.add_argument('--json', action='store_true', help='print the counts and plan windows as JSON')
    cx.add_argument('--home', type=Path, help=home_help)
    oc = ig.add_parser('opencode', help='OpenCode session database (read-only) as agent opencode')
    oc.add_argument('--opencode-dir', type=Path,
                    help='OpenCode data dir or database file (default: $OPENCODE_DATA_DIR, else $XDG_DATA_HOME/opencode, else ~/.local/share/opencode)')
    oc.add_argument('--since', type=_positive, help='only calls from the last N days (default: everything on disk)')
    oc.add_argument('--dry-run', action='store_true', help='map and validate only; write nothing')
    oc.add_argument('--json', action='store_true', help='print the counts as JSON')
    oc.add_argument('--home', type=Path, help=home_help)
    it = commands.add_parser(
        'init', help='first run: find Claude Code, Codex, OpenCode and Hermes data, ingest it, show the top finding')
    it.add_argument('--claude-dir', type=Path,
                    help='transcripts dir (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
    it.add_argument('--codex-dir', type=Path, help='Codex home (default: $CODEX_HOME, else ~/.codex)')
    it.add_argument('--opencode-dir', type=Path, help='OpenCode data dir or database (default: $OPENCODE_DATA_DIR, '
                                                     'else $XDG_DATA_HOME/opencode, else ~/.local/share/opencode)')
    it.add_argument('--since', type=_positive,
                    help='only ingest calls from the last N days (default: everything on disk)')
    it.add_argument('--dry-run', action='store_true', help='detect and report only; write nothing')
    it.add_argument('--json', action='store_true', help='print one tokenscope.init.v1 JSON object')
    it.add_argument('--home', type=Path, help=home_help)
    sh = commands.add_parser('share', help='a sanitised summary safe to paste into an issue: counts and rule outcomes, no names or paths')
    sh.add_argument('--days', type=_positive, default=7, help='window, as for optimise (default 7)')
    sh.add_argument('--claude-dir', type=Path, help='Claude Code transcripts (default: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)')
    sh.add_argument('--home', type=Path, help=home_help)
    hk = commands.add_parser('hook', help='agent plugin entry: start one background ingest and return (always exits 0)')
    hk.add_argument('agent', choices=('claude-code', 'codex'))
    hk.add_argument('--event', help='hook event name, only for the one-line error log')
    hk.add_argument('--_run-ingest', dest='run_ingest', action='store_true', help=argparse.SUPPRESS)  # the detached child
    hk.add_argument('--since', type=_positive, help=argparse.SUPPRESS)
    wd = commands.add_parser('dashboard', help='local web dashboard over every ledger (loopback only, read-only; Ctrl-C stops)')
    wd.add_argument('--port', type=_port, default=0, metavar='PORT', help='default 0: a free port')
    wd.add_argument('--no-open', action='store_true', help='print the URL and do not open a browser')
    wd.add_argument('--days', type=_days_arg, default=7, help='day range the page opens with, 1-90 (default 7)')
    wd.add_argument('--home', type=Path, help=home_help)
    mc = commands.add_parser('mcp', help='read-only MCP server over stdio exposing these reports as tools (no network, no writes)')
    mc.add_argument('--home', type=Path, help=home_help)
    sl = commands.add_parser('statusline', help="one-line status for Claude Code's statusLine setting (reads its JSON on stdin)")
    from .statusline import add_arguments
    add_arguments(sl)
    pc = commands.add_parser('pilot-check', help='compare recorded Hermes sessions with ledger coverage')
    pc.add_argument('--state-db', type=Path, required=True)
    pc.add_argument('--ledger', type=Path, action='append', required=True,
                    help="this profile's ledger first; repeat for other profiles' ledgers (delegated children)")
    pc.add_argument('--session', action='append', default=[])
    pc.add_argument('--day', help='UTC day YYYY-MM-DD, selected by sessions.ended_at')
    pc.add_argument('--since', type=float, help='with --day: skip sessions that started before this epoch time')
    pc.add_argument('--stop-rule', action='store_true',
                    help='append the OPERATOR STOP RULE input (S, T, k, attempt_upper_bound); never affects the verdict')
    for flag, default in (('max-turns', 60), ('api-max-retries', 2), ('auto-recovery-cycles', 0), ('stream-retries', 2),
                          ('compression-max-attempts', 3)):
        pc.add_argument(f'--{flag}', type=int, default=default, help='pinned Hermes value (default %(default)s)')
    pc.add_argument('--daily-limit', type=int, default=720, help='operator daily stop on attempt_upper_bound (default %(default)s)')
    pc.add_argument('--window-limit', type=int, default=180, help='operator 5-minute stop on k x message rows (default %(default)s)')
    return parser


def _parse(parser, argv):
    """parse_args, except that a bad `hook` line (an unknown agent) exits 0 and silent: a hook never fails its host."""
    if (sys.argv[1:] if argv is None else argv)[:1] != ['hook']:
        return parser.parse_args(argv)
    try:
        with open(os.devnull, 'w') as quiet, contextlib.redirect_stderr(quiet):
            return parser.parse_args(argv)
    except SystemExit:
        return None


def _ingest(args):
    if args.source == 'opencode':
        from . import opencode

        return opencode.run(args)
    if args.source == 'codex':
        from . import codex

        return codex.run(args)
    if args.source == 'claude-code':
        from . import claudecode

        return claudecode.run(args)
    from . import otel

    return otel.run_ingest(args)


def main(argv=None, *, ingest_timeout=10.0):
    """``ingest_timeout``: seconds an ingest waits for a busy ledger. The hook's child passes the short default."""
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ['statusline']:  # runs on every Claude Code prompt: skip the ~80 ms full parser build
        from . import statusline

        return statusline.main(argv[1:])
    parser = build_parser()
    args = _parse(parser, argv)
    if args is None:
        return 0
    if args.command == 'experiment' and args.store is None:
        from . import experiment

        args.store = experiment.STORE
    if (args.db is not None and args.command not in DB_COMMANDS | {'hook'}
            and not (args.command == 'context' and args.action == 'inspect') and not _scope_to_db(args)):
        return 2
    if args.command == 'mcp':
        from . import mcpserver

        return mcpserver.run(args)
    if args.command == 'statusline':
        from . import statusline

        return statusline.run(args)
    if args.command == 'hook':
        from . import hookrun

        return hookrun.run(args)
    if args.command == 'pilot-check':
        from .pilot_check import EXIT_CODES, check

        params = dict(max_turns=args.max_turns, api_max_retries=args.api_max_retries,
                      auto_recovery_cycles=args.auto_recovery_cycles, stream_retries=args.stream_retries,
                      compression_max_attempts=args.compression_max_attempts, daily_limit=args.daily_limit,
                      window_limit=args.window_limit) if args.stop_rule else None
        report = check(args.state_db, args.ledger, args.session, args.day, params, since=args.since)
        print(json.dumps(report, indent=2))
        return EXIT_CODES[report['verdict']]
    if args.command in ('optimise', 'optimize'):
        from . import optimise

        return optimise.run(args)
    if args.command in ('profile', 'demo'):
        from . import demo, profile

        return {'profile': profile, 'demo': demo}[args.command].run(args)
    if args.command == 'init':
        from . import init

        return init.run(args)
    if args.command == 'share':
        from . import share

        return share.run(args)
    if args.command == 'dashboard':
        from . import webdash

        return webdash.run(args)
    if args.command == 'record':
        return _record(args)
    if args.command == 'eval':
        from . import evalharness

        return evalharness.run(args)
    if args.command == 'compress-experiment':
        from . import compressexp

        return compressexp.run(args)
    if args.command == 'ingest':
        previous, core.WRITER_TIMEOUT = core.WRITER_TIMEOUT, ingest_timeout  # a person is waiting: outwait a background ingest
        try:
            return _ingest(args)
        finally:
            core.WRITER_TIMEOUT = previous
    if args.command == 'otlp-receiver':
        from . import otel

        return otel.run_receiver(args)
    if args.command == 'outcome':
        from . import outcomes

        return outcomes.run_outcome(args)
    if args.command == 'counterfactual':
        from . import counterfactual

        return counterfactual.run(args)
    if args.command == 'route':
        from . import routing

        if args.route == 'recommend':
            from . import route_recommend

            return route_recommend.run(args)
        return routing.run(args)
    if args.command == 'cache-sim':
        from . import cachesim

        return cachesim.run(args)
    if args.command in ('check', 'outcomes', 'budgets'):
        from . import budgets, gate, outcomes

        if args.command == 'budgets' and not 0 < args.percentile <= 100:
            parser.error('--percentile must be in (0, 100]')
        return {'check': gate, 'outcomes': outcomes, 'budgets': budgets}[args.command].run(args)
    if args.command == 'alert':
        return _alert(args)
    if args.command == 'handoff':
        from .handoff import write_auto

        target = write_auto(args.cwd)
        print(target if target else 'handoff: cwd is not a directory')
        return int(target is None)
    if args.command == 'export':
        return _export(args)
    if args.command == 'report':
        from . import report

        return report.run(args)
    if args.command == 'experiment':
        return _experiment(args, parser)
    if args.command == 'cachebust' and args.action in ('on', 'off', 'status'):
        from . import cachebust

        db = args.db or _default_db()
        data_dir = db.parent  # the directory the plugin's register() reads: beside this profile's ledger
        out = {}
        if args.action != 'status':
            try:
                cachebust.set_enabled(data_dir, args.action == 'on')
                if args.action == 'off':
                    out = cachebust.forget(data_dir, db)
            except OSError as exc:
                print(f'tokenscope: could not write {data_dir}: {exc}', file=sys.stderr)
                return 2
        out = {**cachebust.status(data_dir), 'settings_dir': str(data_dir), **out,
               'note': 'on takes effect when Hermes next starts. off deletes the key and the stored digests; a running '
                       'Hermes stops its hook within 5 s and deletes the digests it wrote since'}
        print(json.dumps(out, indent=2))
        return 0
    if args.command in V2 and getattr(args, 'action', None) != 'inspect':
        return _v2(args)
    try:
        db = args.db or _default_db()
        if args.command == 'stats':
            data = summary(db)
        elif args.command == 'diagnose':
            from .diagnose import diagnose

            data = diagnose(db, args.state_db, args.weights, args.multipliers, args.cap, args.rebuild_min, args.ttl_split)
        elif args.command == 'cachebust':
            from .cachebust import render, report

            data = report(db, args.ttl, args.min_lost)
            if not args.json:
                print(render(data))
                return 0
        elif args.command == 'context':
            from .context import inspect_fixture

            data = inspect_fixture(db)
        elif args.command == 'task':
            rows = inspect_task(db, args.task_id)
            data = rows if args.action == 'export' else {'task_id': args.task_id, 'requests': rows}
        else:
            health = _health(db, doctor=args.command == 'doctor')
            if args.command == 'doctor':
                health.update(_doctor_extras(db))
            print(json.dumps(health, indent=2))
            return int(args.command == 'doctor' and (health['integrity'] != 'ok' or health.get('journal_mode') != 'wal'
                                                     or health.get('schema_version', 0) > LEDGER_SCHEMA_VERSION))
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({'error': 'ledger_unavailable', 'type': type(error).__name__}))
        return 1
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(data, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
