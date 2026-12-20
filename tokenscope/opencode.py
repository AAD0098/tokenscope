"""Read-only OpenCode session source (docs/opencode.md).

Usage rows: one ``tokenscope.usage.v1`` event per assistant message, written through ``sdk.record_many`` as agent
``opencode`` (idempotent on ``event_id``). OpenCode v2 keeps sessions in a SQLite database (``opencode.db`` under its
XDG data directory); v1 stored JSON files, which this adapter does not read. Invariants: the database is opened
read-only and only ever queried; no prompt, reply, tool content, error message, path or title is read or written
(the SQL extracts only timestamps, token counts, identifiers and status fields); unreadable databases and rows that
cannot be mapped are skipped and counted, errors never echo content. A missing token field stays NULL: unknown is not
zero.
"""

import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import sdk
from .claudecode import _int

AGENT = 'opencode'

_COLUMNS = """SELECT session_id, id,
    json_extract(data, '$.time.created'), json_extract(data, '$.time.firstToken'),
    json_extract(data, '$.time.streamed'), json_extract(data, '$.time.completed'),
    json_extract(data, '$.model.providerID'), json_extract(data, '$.model.id'),
    json_extract(data, '$.tokens.input'), json_extract(data, '$.tokens.output'), json_extract(data, '$.tokens.reasoning'),
    json_extract(data, '$.tokens.cache.read'), json_extract(data, '$.tokens.cache.write'),
    json_extract(data, '$.error.type'), json_extract(data, '$.error.status'), json_extract(data, '$.finish')
    FROM session_message WHERE type = 'assistant'"""


def default_dir(arg=None):
    """OpenCode data directory: --opencode-dir, else $OPENCODE_DATA_DIR, else $XDG_DATA_HOME/opencode, else
    ~/.local/share/opencode."""
    if arg:
        return Path(arg)
    if os.environ.get('OPENCODE_DATA_DIR'):
        return Path(os.environ['OPENCODE_DATA_DIR'])
    xdg = os.environ.get('XDG_DATA_HOME')
    return Path(xdg) / 'opencode' if xdg else Path.home() / '.local' / 'share' / 'opencode'


def databases(data_dir, skipped):
    """``opencode*.db`` files directly under the data directory (per-release-channel databases included). A plain file
    only; links and unreadable entries are counted, not followed."""
    root = Path(data_dir)
    if root.is_file() and root.name.endswith('.db'):  # --opencode-dir may point at the database file itself
        return [root]
    try:
        names = sorted(os.listdir(root))
    except OSError:
        skipped['unreadable_dir'] += 1
        return []
    found = []
    for name in names:
        path = root / name
        if not (name == 'opencode.db' or (name.startswith('opencode-') and name.endswith('.db'))):
            continue
        if os.path.islink(path) or not path.is_file():
            skipped['link'] += 1
        else:
            found.append(path)
    return found


def _ro(path):
    """Open the database strictly read-only: the database file is never modified. (SQLite may still create its ``-shm``
    sidecar when OpenCode keeps the database in WAL mode.)"""
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)  # as_uri escapes ? # % in the path


def _ms(v):
    """Epoch seconds of a millisecond timestamp (a JSON number), else None."""
    if type(v) in (int, float) and math.isfinite(v) and 0 < v < 32503680000000:  # 3000-01-01 in ms; later values are not trusted
        return v / 1000
    return None


def _num(v):
    return int(v) if type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 2**31 - 1 and int(v) == v else None


def _text(v):
    return v if type(v) is str and sdk.identifier(v) else None


def _rows(db, skipped):
    """Assistant-message rows of one database, without any message content: the SELECT extracts only the mapped
    fields, so prompt, reply, tool and error text never leaves the database file."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if 'session_message' not in tables:  # an OpenCode v1.x install has no SQLite database at all; an older v2 schema differs
        skipped['no_session_message_table'] += 1
        return
    skipped['corrupt_json'] += db.execute(
        "SELECT count(*) FROM session_message WHERE type = 'assistant' AND NOT json_valid(data)").fetchone()[0]
    yield from db.execute(f'{_COLUMNS} AND json_valid(data)')


def _event(row, skipped):
    """One usage event of an assistant row, or None when the row cannot or must not be recorded. ``input_tokens``
    is the total prompt: OpenCode's ``input`` is the non-cached part, so read and write are added; any missing part
    keeps the total unknown."""
    session, mid, created, first, streamed, completed, provider, model, inp, out, reasoning, cread, cwrite, \
        errtype, status, finish = row
    tokens_known = any(_num(v) is not None for v in (inp, out, reasoning, cread, cwrite))
    if not tokens_known and not errtype:
        skipped['no_usage'] += 1
        return None
    started = _ms(created)
    if started is None:
        skipped['bad_timestamp'] += 1
        return None
    ended = _ms(completed) or _ms(streamed)
    if ended is None and not errtype:
        skipped['in_progress'] += 1  # no completion time yet: the response is still streaming or was cut off
        return None
    parts = [_num(inp), _num(cread), _num(cwrite)]
    output, think = _num(out), _num(reasoning)
    digest = hashlib.sha256(f'{session}\n{mid}'.encode()).hexdigest()[:32]
    return {'agent': AGENT, 'outcome': 'failure' if errtype else 'success', 'kind': 'main',
            'event_id': f'oc-{digest}', 'provider': _text(provider), 'model': _text(model),
            'session_id': _text(session), 'started_at': started, 'ended_at': ended, 'first_chunk_at': _ms(first),
            'finish_reason': _text(finish), 'error_type': _text(errtype) if errtype else None,
            'status_code': _int(status) if errtype else None,
            'input_tokens': None if None in parts else sum(parts), 'cached_input_tokens': parts[1],
            'cache_write_tokens': parts[2], 'output_tokens': output, 'reasoning_tokens': think}


def ingest(data_dir, home=None, since_days=None, dry_run=False, now=None):
    """Scan, map and (unless dry_run) record. Returns counts only. One response counts once even across per-channel
    database copies; ``sdk.record_many`` deduplicates on re-runs."""
    now = now or time.time()
    since = now - since_days * 86400 if since_days else None
    skipped, found = Counter(), {}
    files = databases(data_dir, skipped)
    for path in files:
        try:
            with closing(_ro(path)) as db:
                for row in _rows(db, skipped):
                    e = _event(row, skipped)
                    if e is not None:
                        found.setdefault(e['event_id'], e)
        except (OSError, sqlite3.Error):
            skipped['unreadable_db'] += 1
    events = []
    for e in found.values():
        if since is not None and e['started_at'] < since:
            skipped['before_since'] += 1
            continue
        try:
            sdk.validate(e)
            events.append(e)
        except ValueError:
            skipped['rejected_invalid'] += 1
    calls, written, rejected = len(events), 0, 0
    if events and not dry_run:
        written, bad = sdk.record_many(events, home)
        rejected = len(bad)
        skipped['rejected_invalid'] += rejected
    skipped = {k: v for k, v in sorted(skipped.items()) if v}
    return {'files': len(files), 'calls': calls, 'written': written,
            'duplicates': 0 if dry_run else calls - written - rejected, 'skipped': skipped, 'dry_run': dry_run}


def run(args):
    """CLI handler for ``tokenscope ingest opencode``."""
    try:
        out = ingest(default_dir(args.opencode_dir), args.home, args.since, args.dry_run)
    except (OSError, sqlite3.Error) as exc:
        print(f'tokenscope ingest opencode: could not write ledger: {type(exc).__name__}', file=sys.stderr)
        return 2
    except ValueError:  # an invalid TOKENSCOPE_MAX_BYTES / TOKENSCOPE_RETENTION_SECONDS setting; fixed text only
        print('tokenscope ingest opencode: invalid TOKENSCOPE_MAX_BYTES or TOKENSCOPE_RETENTION_SECONDS setting',
              file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        skips = ', '.join(f'{k} {v}' for k, v in out['skipped'].items()) or 'none'
        print(f"files {out['files']}, calls {out['calls']}, written {out['written']}, "
              f"duplicates {out['duplicates']}, skipped: {skips}" + (' (dry run: nothing written)' if args.dry_run else ''))
    return 0
