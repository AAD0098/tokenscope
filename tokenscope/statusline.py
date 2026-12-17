"""`tokenscope statusline`: one short line for Claude Code's `statusLine` setting. Reads Claude Code's status JSON on
stdin (bounded, any field may be missing) and adds one TokenScope signal: tokens in the last 24 h across every ledger,
cached in <home>/tokenscope/statusline-cache.json for 60 s so a call stays fast. Never prints money (Claude Code's
cost field is ignored on purpose), never raises, always exits 0. Tokens are what ledgers recorded; unknown stays unknown.
"""

import argparse
import json
import os
import sqlite3
import sys
import time

MAX_STDIN = 256 * 1024
TTL = 60
CONFIG = {'statusLine': {'type': 'command', 'command': 'tokenscope statusline', 'padding': 0}}
CACHE = 'statusline-cache.json'


def _num(v):
    """A finite number or None (bools and strings are not numbers here)."""
    return v if type(v) in (int, float) and v == v and abs(v) != float('inf') else None


def _get(d, *path):
    for k in path:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def human(n):
    for limit, suffix in ((1e9, 'B'), (1e6, 'M'), (1e3, 'k')):
        if n >= limit:
            return f'{n / limit:.1f}'.rstrip('0').rstrip('.') + suffix
    return str(int(n))


def _name(text):
    return ''.join(c for c in str(text) if c.isprintable())[:24].strip()


SUM_24H = ('SELECT COUNT(*), COUNT(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL THEN 1 END), '
           'SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)) FROM requests WHERE outcome = \'success\' '
           "AND typeof(started_at) IN ('integer', 'real') AND started_at >= ?")
BUDGET = 1.0  # seconds a refresh may take before it is abandoned (the stale value is served instead)
STALE = 86400  # a cached value this old is still shown, marked with a trailing ~


def _sum_24h(home, since):
    """(rows, rows with known usage, tokens, a ledger was skipped) over every ledger, summed in SQL. Raises TimeoutError past BUDGET."""
    from .core import reader
    from .sources import profile_dirs

    deadline = time.monotonic() + BUDGET
    rows = known = total = 0
    skipped = False
    for _name, d in profile_dirs(home):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                db.set_progress_handler(lambda: time.monotonic() > deadline, 20000)
                n, k, t = db.execute(SUM_24H, (since,)).fetchone()
        except (OSError, sqlite3.Error):
            if time.monotonic() > deadline:
                raise TimeoutError from None
            skipped = True
            continue
        rows, known, total = rows + n, known + k, total + (t or 0)
    return rows, known, total, skipped


def _read_cache(path, home, now):
    try:
        c = json.loads(path.read_text())
        if c['home'] == str(home) and 0 <= now - c['at'] < STALE and type(c['tokens']) is int and type(c['unknown']) is int:
            return c
    except (OSError, ValueError, KeyError, TypeError):
        pass


def _write_cache(path, c):
    tmp = path.with_name(f'{CACHE}.{os.getpid()}')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(json.dumps(c))
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def tokens_24h(home, now=None):
    """(tokens known in the last 24 h, rows with unknown usage, stale) or None when no ledger has rows. Cached for TTL
    seconds beside the ledgers. A refresh that fails or runs past BUDGET serves the last value (up to 24 h old) as stale
    and is not retried for TTL seconds; a sum that skipped an unreadable ledger is cached as stale too."""
    now = now or time.time()
    path = home / 'tokenscope' / CACHE
    c = _read_cache(path, home, now)
    if c and (now - c['at'] < TTL or now < c.get('retry_at', 0)):
        return (c['tokens'], c['unknown'], bool(c.get('stale'))) if c.get('rows') else None
    try:
        rows, known, total, skipped = _sum_24h(home, now - 86400)
    except Exception:  # noqa: BLE001 - slow or broken ledger: show the last value, marked stale, back off for TTL
        if path.parent.is_dir():  # no usable cache: record the failure anyway so the next render does not re-pay BUDGET
            _write_cache(path, dict(c, stale=True, retry_at=now + TTL) if c else
                         {'home': str(home), 'at': now, 'tokens': 0, 'unknown': 0, 'rows': False, 'stale': True,
                          'retry_at': now + TTL})
        return (c['tokens'], c['unknown'], True) if c and c.get('rows') else None
    if path.parent.is_dir():
        _write_cache(path, {'home': str(home), 'at': now, 'tokens': total, 'unknown': rows - known, 'rows': rows > 0, 'stale': skipped})
    return (total, rows - known, skipped) if rows else None


def render(data, home, ascii_only=False, now=None):
    parts = []
    used = _num(_get(data, 'context_window', 'used_percentage'))
    if used is not None:
        parts.append(f'ctx {used:.0f}%')
    ratio = _num(_get(data, 'prompt_cache', 'hit_ratio'))
    if ratio is not None and 0 <= ratio <= 1:
        parts.append(f'cache {ratio * 100:.0f}%')
    model = _name(_get(data, 'model', 'display_name') or '')
    if model:
        parts.append(model)
    try:
        seen = tokens_24h(home, now)
    except Exception:  # noqa: BLE001 - a broken ledger must not break the status line
        seen = None
    if seen:
        parts.append(f'24h {human(seen[0])} tok' + ('+?' if seen[1] else '') + ('~' if seen[2] else ''))
    line = (' | ' if ascii_only else ' \u00b7 ').join(parts) or 'tokenscope'
    return line.encode('ascii', 'replace').decode() if ascii_only else line


def add_arguments(p):
    p.add_argument('--print-config', action='store_true', help='print the settings.json snippet; edits nothing')
    p.add_argument('--ascii', action='store_true', help='ASCII-only output')
    p.add_argument('--home', help='Hermes home (default: HERMES_HOME root, else %%LOCALAPPDATA%%/hermes or ~/.hermes)')


def main(argv):
    p = argparse.ArgumentParser(prog='tokenscope statusline')
    add_arguments(p)
    try:
        args = p.parse_args(argv)
    except SystemExit:  # a bad flag must not break the status bar
        sys.stdout.buffer.write(b'tokenscope\n')
        return 0
    return run(args)


def run(args):
    if args.print_config:
        print(json.dumps(CONFIG, indent=2))
        return 0
    line = 'tokenscope'
    try:
        from .sources import hermes_home

        raw = sys.stdin.buffer.read(MAX_STDIN)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = {}
        line = render(data if isinstance(data, dict) else {}, hermes_home(args.home), args.ascii)
    except Exception:  # noqa: BLE001 - status lines never fail
        pass
    try:
        sys.stdout.buffer.write((line.encode('ascii', 'replace') if args.ascii else line.encode('utf-8', 'replace')) + b'\n')
        sys.stdout.buffer.flush()
    except Exception:  # noqa: BLE001
        pass
    return 0
