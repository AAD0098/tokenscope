"""Read-only OpenAI Codex session source (docs/codex.md).

Usage rows: one ``tokenscope.usage.v1`` event per model response, written through ``sdk.record_many`` as agent
``codex`` (idempotent on ``event_id``). Invariants: session files are only read; no prompt, reply, tool content, path,
cwd, git data, instruction text or account/user id is written anywhere; unreadable or unknown lines are skipped and
counted, errors never echo content. Plan-window percentages (``load_limits``) are read by `ingest codex`, never stored.
"""

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import sdk, sources
from .claudecode import _epoch, _int, _lines, _s, transcripts

try:  # Python 3.14+; older interpreters count archived .zst files as skipped instead of adding a dependency
    from compression import zstd
except ImportError:
    zstd = None

AGENT = 'codex'
KEEP = ('"session_meta"', '"turn_context"', '"token_usage_record"', '"token_count"', '"task_complete"')
CHECKPOINT = 'codex-checkpoint.json'
MAX_EPOCH = 32503680000  # 3000-01-01; Windows gmtime fails a little past it, so later values are treated as absent
MAX_LIMIT_FILES = 50
PLAN = re.compile(r'[A-Za-z0-9_.-]{1,32}')
FIELDS = {'input_tokens': 'input_tokens', 'cached_input_tokens': 'cached_input_tokens',
          'cache_write_tokens': 'cache_write_input_tokens', 'output_tokens': 'output_tokens',
          'reasoning_tokens': 'reasoning_output_tokens'}


class ReadError(Exception):
    """Reading Codex files failed (message is only the OSError class name)."""


def default_dir(arg=None):
    """Codex home: --codex-dir, else $CODEX_HOME, else ~/.codex."""
    return Path(arg) if arg else Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def session_files(codex_dir, skipped):
    """``sessions/**/*.jsonl``, ``archived_sessions/*.jsonl`` and ``*.jsonl.zst`` (links and escapes not followed)."""
    root = Path(codex_dir)
    found = transcripts(root / 'sessions', skipped, ('.jsonl',)) if (root / 'sessions').is_dir() else []
    if (root / 'archived_sessions').is_dir():
        found += [p for p in transcripts(root / 'archived_sessions', skipped, ('.jsonl', '.jsonl.zst'))
                  if p.parent == root / 'archived_sessions']
    return found


def _opener(path):
    if str(path).endswith('.zst'):
        return lambda p, encoding, errors: zstd.open(p, 'rt', encoding=encoding, errors=errors)
    return open


def _usage(u):
    """Mapped token fields of a Codex usage dict (absent -> None), or None when it holds no counts at all."""
    if type(u) is not dict:
        return None
    out = {k: _int(u.get(v)) for k, v in FIELDS.items()}
    return out if out['input_tokens'] is not None or out['output_tokens'] is not None else None


def _file_events(path, skipped, stats):
    """Events of one session file (before ``since`` and validation). token_usage_record lines count; token_count
    (older builds) only covers the span before the file's first token_usage_record, so no response counts twice."""
    state = {'provider': 'openai', 'model': None, 'turn': None, 'session': None}
    records, counts, last_total = [], [], None
    try:
        for obj in _lines(path, skipped, KEEP, _opener(path)):
            kind, p = obj.get('type'), obj.get('payload')
            if type(p) is not dict:
                continue
            if kind == 'session_meta':
                if state['session'] is None:
                    state['session'] = _s(p.get('id')) or _s(p.get('session_id'))
                    if sdk.identifier(p.get('model_provider')):
                        state['provider'] = p['model_provider']
                    if type(p.get('source')) is dict:
                        stats['subagent_threads'] += 1
            elif kind == 'turn_context':
                state['model'] = _s(p.get('model')) or state['model']
                state['turn'] = _s(p.get('turn_id')) or state['turn']
            elif kind == 'task_complete' or (kind == 'event_msg' and p.get('type') == 'task_complete'):
                if type(p.get('error')) is dict:
                    stats['failed_turns'] += 1
                    err = p['error'].get('codex_error_info')
                    stats['usage_limit_turns'] += err == 'usage_limit_exceeded'
            elif kind == 'token_usage_record':
                u = _usage(p.get('usage'))
                records.append((_epoch(obj.get('timestamp')), u, _s(p.get('thread_id')) or _s(p.get('session_id')),
                                _s(p.get('response_id')), _s(p.get('model')), _s(p.get('turn_id')), dict(state)))
            elif kind == 'event_msg' and p.get('type') == 'token_count':
                info = p.get('info')
                total = info.get('total_token_usage') if type(info) is dict else None
                if type(info) is dict and type(info.get('last_token_usage')) is dict and total != last_total:
                    tot = total.get('total_tokens') if type(total) is dict else None
                    counts.append((_epoch(obj.get('timestamp')), _usage(info['last_token_usage']), _int(tot),
                                   dict(state)))
                last_total = total if total is not None else last_total
    except Exception:  # noqa: BLE001 - a corrupt .zst stream or similar: skip the rest of this file, never echo it
        skipped['unreadable_file'] += 1
    events = []
    for ts, use, thread, rid, model, turn, st in records:
        thread = thread or st['session']
        if use is None or not rid or not thread:
            skipped['no_usage'] += 1
            continue
        digest = hashlib.sha256(f'{thread}\n{rid}'.encode()).hexdigest()[:32]
        events.append(_event(ts, f'cx-{digest}', use, model or st['model'], thread, turn or st['turn'],
                             st['provider'], skipped))
    stamps = [r[0] for r in records if r[0] is not None]
    first = min(stamps) if stamps else None
    for ts, use, total, st in counts:
        if records and (ts is None or first is None or ts >= first):
            continue
        if use is None or total is None or not st['session']:
            skipped['no_usage'] += 1
            continue
        digest = hashlib.sha256(f"{st['session']}\ntc\n{total}".encode()).hexdigest()[:32]
        events.append(_event(ts, f'cx-{digest}', use, st['model'], st['session'], st['turn'], st['provider'], skipped))
    return [e for e in events if e]


def _event(ts, event_id, use, model, session, turn, provider, skipped):
    if ts is None:
        skipped['bad_timestamp'] += 1
        return None
    return {'agent': AGENT, 'outcome': 'success', 'kind': 'main', 'provider': provider, 'event_id': event_id,
            'model': model, 'session_id': session, 'turn_id': turn, 'started_at': ts, **use}


# --- checkpoint (file path hash -> size, mtime) ----------------------------------------------------------------

def _checkpoint_path(home):
    return sdk.ledger_path(sources.hermes_home(home), AGENT).parent / CHECKPOINT


def _key(path, root):
    """Hash of the path relative to the Codex dir (posix form), so no absolute path or user name is derivable."""
    try:
        rel = Path(path).relative_to(root).as_posix()
    except ValueError:
        try:
            rel = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            rel = Path(path).name  # never the absolute path: the name holds only the thread id and a timestamp
    return hashlib.sha256(rel.encode('utf-8', 'replace')).hexdigest()


def _load_checkpoint(home):
    try:
        data = json.loads(_checkpoint_path(home).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if type(data) is dict else {}


def _save_checkpoint(home, data):
    path = _checkpoint_path(home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ingest(codex_dir, home=None, since_days=None, dry_run=False, full=False, now=None):
    """Scan, map and (unless dry_run) record. Returns counts only. A file whose size and mtime match the checkpoint
    is skipped; the checkpoint is saved only after a successful write and never when ``since_days`` cut calls off."""
    now = now or time.time()
    since = now - since_days * 86400 if since_days else None
    skipped, stats, found = Counter(), Counter(), {}
    try:
        files = session_files(codex_dir, skipped)
    except OSError as exc:
        raise ReadError(type(exc).__name__) from None
    old = {} if full else _load_checkpoint(home)
    old = {k: v for k, v in old.items() if type(v) is dict}  # an old/foreign checkpoint is just a full re-read
    new = {}
    for path in files:
        try:
            st = path.stat()
        except OSError:
            skipped['unreadable_file'] += 1
            continue
        mark = {'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
        if old.get(_key(path, codex_dir)) == mark:
            stats['unchanged_files'] += 1
            new[_key(path, codex_dir)] = mark
            continue
        if str(path).endswith('.zst') and zstd is None:
            skipped['zst_unsupported'] += 1
            continue
        bad = skipped['unreadable_file']
        for e in _file_events(path, skipped, stats):  # read errors inside a file are counted as unreadable_file
            found.setdefault(e['event_id'], e)  # one call per response, even across forked/archived copies
        if skipped['unreadable_file'] == bad:  # an unreadable file is retried next run
            new[_key(path, codex_dir)] = mark
    events = list(found.values())
    if since is not None:
        kept = [e for e in events if e['started_at'] >= since]
        skipped['before_since'] = len(events) - len(kept)
        events = kept
    valid = []
    for e in events:
        try:
            sdk.validate(e)
            valid.append(e)
        except ValueError:
            skipped['rejected_invalid'] += 1
    calls, written, rejected = len(valid), 0, 0
    if valid and not dry_run:
        written, bad = sdk.record_many(valid, home)
        rejected = len(bad)
        skipped['rejected_invalid'] += rejected
    if not dry_run and since is None:
        _save_checkpoint(home, new)
    skipped = {k: v for k, v in sorted(skipped.items()) if v}
    return {'files': len(files), 'calls': calls, 'written': written,
            'duplicates': 0 if dry_run else calls - written - rejected, 'skipped': skipped, **dict(sorted(stats.items())),
            'dry_run': dry_run}


# --- plan windows (shown by ingest codex, never stored) ------------------------------------------------------------------

def _plan(v):
    return v if type(v) is str and PLAN.fullmatch(v) else None


def _label(minutes):
    return {300: '5h', 10080: 'weekly'}.get(minutes) or f'{minutes}m'


def _iso(epoch):
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except (OverflowError, OSError, ValueError):  # out of the platform's range (Windows: past year 3000)
        return None


def load_limits(codex_dir, now=None):
    """The newest ``rate_limits`` snapshot Codex itself reported, or None. Files are read newest-mtime first and the
    search stops once no remaining file can hold a newer line. Percentages are Codex's, not TokenScope measurements."""
    now = now or time.time()
    found = []
    for path in session_files(codex_dir, Counter()):
        try:
            found.append((path.stat().st_mtime, path))
        except OSError:
            pass
    best = None
    for mtime, path in sorted(found, reverse=True)[:MAX_LIMIT_FILES]:
        if str(path).endswith('.zst') and zstd is None:
            continue
        try:
            for obj in _lines(path, Counter(), ('"rate_limits"',), _opener(path)):
                p = obj.get('payload')
                ts = _epoch(obj.get('timestamp'))
                if type(p) is dict and p.get('type') == 'token_count' and type(p.get('rate_limits')) is dict \
                        and ts is not None and 0 <= ts < MAX_EPOCH and (best is None or ts >= best[0]):
                    best = (ts, p['rate_limits'])
        except Exception:  # noqa: BLE001 - a file that fails midway still ends the search if it yielded limits
            pass
        if best:  # newest file that reports limits wins
            break
    if best is None:
        return None
    ts, rl = best
    windows = []
    for name in ('primary', 'secondary'):
        w = rl.get(name)
        pct = w.get('used_percent') if type(w) is dict else None
        if type(pct) not in (int, float) or not math.isfinite(pct):
            continue
        minutes, reset = _int(w.get('window_minutes')), w.get('resets_at')
        reset = reset if type(reset) in (int, float) and 0 <= reset < MAX_EPOCH else None
        windows.append({'window': _label(minutes) if minutes else name, 'used_percent': pct,
                        'resets_at': _iso(reset) if reset is not None else None,
                        'stale': reset is not None and reset < now, 'source': 'reported by Codex'})
    return {'at': _iso(ts), 'plan_type': _plan(rl.get('plan_type')), 'windows': windows}


def _limits_text(limits):
    parts = []
    for w in limits['windows']:
        reset = f" (resets {w['resets_at']}{', already passed: stale' if w['stale'] else ''})" if w['resets_at'] else ''
        parts.append(f"{w['window']} {w['used_percent']:g}% used{reset}")
    plan = f", plan {limits['plan_type']}" if limits['plan_type'] else ''
    return (f"Codex plan windows (reported by Codex at {limits['at']}{plan}; Codex's percentages, "
            f"not TokenScope measurements): " + ', '.join(parts))


def run(args):
    """CLI handler for ``tokenscope ingest codex``."""
    root = default_dir(args.codex_dir)
    try:
        out = ingest(root, args.home, args.since, args.dry_run, args.full)
    except ReadError as exc:  # fixed text only: never a path or content
        print(f'tokenscope ingest codex: could not read Codex files: {exc}', file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(f'tokenscope ingest codex: could not write ledger: {type(exc).__name__}', file=sys.stderr)
        return 2
    except ValueError:  # an invalid TOKENSCOPE_MAX_BYTES / TOKENSCOPE_RETENTION_SECONDS setting; fixed text only
        print('tokenscope ingest codex: invalid TOKENSCOPE_MAX_BYTES or TOKENSCOPE_RETENTION_SECONDS setting',
              file=sys.stderr)
        return 3
    try:
        out['limits'] = load_limits(root)
    except (OSError, ValueError, OverflowError):
        out['limits'] = None
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    skips = ', '.join(f'{k} {v}' for k, v in out['skipped'].items()) or 'none'
    extra = ''.join(f', {k.replace("_", " ")} {out[k]}' for k in ('unchanged_files', 'subagent_threads', 'failed_turns',
                                                                  'usage_limit_turns') if out.get(k))
    print(f"files {out['files']}, calls {out['calls']}, written {out['written']}, duplicates {out['duplicates']}"
          f"{extra}, skipped: {skips}" + (' (dry run: nothing written)' if args.dry_run else ''))
    if out['limits']:
        print(_limits_text(out['limits']))
    return 0
