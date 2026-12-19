"""Read-only Claude Code transcript source (docs/claude-code.md).

Usage rows: one ``tokenscope.usage.v1`` event per API response, written through ``sdk.record_many`` as agent
``claude-code`` (idempotent on ``event_id``). Tool results: ``load_tool_results`` has the shape of
``sources.load_tool_results`` and is computed at report time, never stored. Invariants: transcripts are only read;
no prompt, reply, tool content, path, command line or file name is written anywhere (a Read path and Bash family
live in memory for one report); unreadable or unknown lines are skipped and counted, errors never echo content.
"""

import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

from . import core, sdk, sources
from .sources import _words, command_family, distinctive

AGENT = 'claude-code'
SHELLS = ('Bash', 'PowerShell')
COMPACT = 'compact_boundary'
IN_PROGRESS = 120  # seconds: a transcript modified this recently may hold a response that is still streaming


def default_dir(arg=None):
    """Transcript directory: --claude-dir, else $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects. A directory
    that has a ``projects`` child (a Claude config dir) resolves to that child."""
    base = Path(arg) if arg else Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
    return base / 'projects' if (base / 'projects').is_dir() or not arg else base


def _s(v):
    """``v`` if it is a str, else None: transcript values are untrusted and may be any JSON type."""
    return v if type(v) is str else None


_isjunction = getattr(os.path, 'isjunction', lambda p: False)  # Python 3.12+; older: junctions are not detected


def transcripts(claude_dir, skipped=None, suffixes=('.jsonl',)):
    """Every ``*.jsonl`` under the directory: ``<slug>/<session>.jsonl`` and ``<slug>/<session>/subagents/*.jsonl``.
    Symlinks and junctions (files or directories) and anything resolving outside the directory are not followed;
    they are counted in ``skipped['link']``, unreadable directories in ``skipped['unreadable_dir']``."""
    skipped = Counter() if skipped is None else skipped
    root = Path(claude_dir)
    try:
        real = root.resolve()
    except (OSError, RuntimeError):
        skipped['unreadable_dir'] += 1
        return []

    def link(path):
        return os.path.islink(path) or _isjunction(path)

    def escapes(path):  # also catches junctions on Python < 3.12, where isjunction is missing
        try:
            return not Path(path).resolve().is_relative_to(real)
        except (OSError, RuntimeError):
            return True

    found = []
    for here, dirs, names in os.walk(root, followlinks=False, onerror=lambda e: skipped.update(['unreadable_dir'])):
        kept = [d for d in dirs if not (link(os.path.join(here, d)) or escapes(os.path.join(here, d)))]
        skipped['link'] += len(dirs) - len(kept)
        dirs[:] = kept
        for n in names:
            if not n.endswith(suffixes):
                continue
            path = Path(here, n)
            try:
                if link(path) or not path.resolve().is_relative_to(real):
                    skipped['link'] += 1
                elif path.is_file():
                    found.append(path)
            except (OSError, RuntimeError):
                skipped['unreadable_file'] += 1
    return sorted(found)


MAX_LINE = 16 * 1024 * 1024  # characters; a longer transcript line is skipped without being held in memory


def _lines(path, skipped, keep=None, opener=open):
    """JSON objects of one transcript, streamed (only lines containing a ``keep`` substring, if given). Corrupt, oversize or non-object lines are counted, never shown."""
    try:
        with opener(path, encoding='utf-8', errors='replace') as fh:
            while raw := fh.readline(MAX_LINE):
                if not raw.endswith('\n') and len(raw) >= MAX_LINE:
                    while (chunk := fh.readline(1 << 20)) and not chunk.endswith('\n'):
                        pass  # drain the rest of the line
                    skipped['oversize_line'] += 1
                    continue
                if not raw.strip():
                    continue
                if keep and not any(k in raw for k in keep):
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    obj = None
                if type(obj) is dict:
                    yield obj
                else:
                    skipped['corrupt_line'] += 1
    except OSError:
        skipped['unreadable_file'] += 1


def _epoch(text):
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def _int(v):
    return v if type(v) is int and v >= 0 else None


PARTS = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
SPLIT = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')  # under usage.cache_creation: the write's TTL split


def _split(usage):
    cc = usage.get('cache_creation')
    return [_int(cc.get(k)) for k in SPLIT] if type(cc) is dict else [None, None]


def _event(obj, ts):
    """Partial event for an assistant line (key = (message.id, requestId)); unknown parts stay None. ``_p`` holds
    the three input parts until ``_final`` sums them."""
    msg, usage = obj['message'], obj['message']['usage']
    rid, mid = _s(obj.get('requestId')), _s(msg.get('id'))
    digest = hashlib.sha256(f'{rid or ""}\n{mid or ""}'.encode()).hexdigest()[:32]
    return {'event_id': f'cc-{digest}', 'model': _s(msg.get('model')), 'session_id': _s(obj.get('sessionId')),
            'started_at': ts, 'output_tokens': _int(usage.get('output_tokens')), '_p': [_int(usage.get(k)) for k in PARTS],
            '_w': _split(usage)}


def _merge(old, e):
    """Fold another line/file of the same response into ``old``: first timestamp, largest output_tokens, and any
    part or identifier the earlier lines lacked."""
    old['started_at'] = min(old['started_at'], e['started_at'])
    if (e['output_tokens'] or 0) > (old['output_tokens'] or 0):
        old['output_tokens'] = e['output_tokens']
    old['_p'] = [a if a is not None else b for a, b in zip(old['_p'], e['_p'])]
    old['_w'] = [a if a is not None else b for a, b in zip(old['_w'], e['_w'])]
    for k in ('model', 'session_id'):
        old[k] = old[k] if old[k] is not None else e[k]


def _final(e):
    parts, split = e.pop('_p'), e.pop('_w')
    if None in split or parts[2] is None or sum(split) != parts[2]:
        split = [None, None]  # a half split, or one that does not add up to a known total, is not trusted; the total stays
    return {'agent': AGENT, 'outcome': 'success', 'provider': 'anthropic', **e,
            'input_tokens': None if None in parts else sum(parts), 'cached_input_tokens': parts[1],
            'cache_write_tokens': parts[2], 'cache_write_5m_tokens': split[0], 'cache_write_1h_tokens': split[1]}


def _file_events(path, skipped, found):
    """Fold one file's assistant lines into ``found`` {event_id: event}. Repeated lines of one response (same
    message.id + requestId; one per content block, output_tokens grows while streaming) merge into one event. Returns
    the event_id of the file's last response (the one that may still be streaming)."""
    last = None
    for obj in _lines(path, skipped):
        msg = obj.get('message')
        if obj.get('type') != 'assistant' or type(msg) is not dict:
            continue
        usage = msg.get('usage')
        if type(usage) is not dict or not any(_int(usage.get(k)) is not None for k in (*PARTS, 'output_tokens')):
            skipped['no_usage'] += 1
        elif (_s(msg.get('model')) or '').startswith('<'):
            skipped['synthetic_model'] += 1
        elif not (_s(obj.get('requestId')) or _s(msg.get('id'))):
            skipped['no_response_id'] += 1
        elif (ts := _epoch(obj.get('timestamp'))) is None:
            skipped['bad_timestamp'] += 1
        else:
            e = _event(obj, ts)
            last = e['event_id']
            if e['event_id'] in found:
                skipped['merged_repeat_lines'] += 1  # informational: not a lost call
                _merge(found[e['event_id']], e)
            else:
                found[e['event_id']] = e
    return last


def ingest(claude_dir, home=None, since_days=None, dry_run=False, now=None):
    """Scan, map and (unless dry_run) record. Returns counts only. Responses merge across files before dedupe; the
    newest response of a file modified within IN_PROGRESS seconds may still be streaming and is left for a later run."""
    now = now or time.time()
    since = now - since_days * 86400 if since_days else None
    skipped, found, deferred = Counter(), {}, set()
    files = transcripts(claude_dir, skipped)
    for path in files:
        last = _file_events(path, skipped, found)
        try:
            if last and now - path.stat().st_mtime < IN_PROGRESS:
                deferred.add(last)
        except OSError:
            skipped['unreadable_file'] += 1
    skipped['in_progress'] = len(deferred & found.keys())
    events = []
    for eid, e in found.items():
        if eid in deferred:
            continue
        if since is not None and e['started_at'] < since:  # judged on the response's first line, never mid-response
            skipped['before_since'] += 1
            continue
        e = _final(e)
        try:
            sdk.validate(e)
            events.append(e)
        except ValueError:
            skipped['rejected_invalid'] += 1
    calls, written, rejected, upgraded, issues = len(events), 0, 0, 0, []
    if events and not dry_run:
        written, bad = sdk.record_many(events, home)
        rejected = len(bad)
        skipped['rejected_invalid'] += rejected
        if calls - written - rejected > 0:  # some were already stored: complete any that were stored mid-stream
            rejected_at = {i for i, _ in bad}
            try:
                upgraded = _upgrade([e for i, e in enumerate(events) if i not in rejected_at], home)
            except (OSError, sqlite3.Error) as exc:  # the new rows are committed; report, don't fail
                upgraded = None
                issues.append(f'upgrade skipped: {type(exc).__name__}')
    merged = skipped.pop('merged_repeat_lines', 0)  # repeated lines of one response: informational, not skipped calls
    skipped = {k: v for k, v in sorted(skipped.items()) if v}
    return {'files': len(files), 'calls': calls, 'merged_lines': merged, 'written': written,
            'duplicates': 0 if dry_run else calls - written - rejected, 'upgraded': upgraded, 'skipped': skipped,
            'dry_run': dry_run, **({'issues': issues} if issues else {})}


# A stored response is only ever completed, never rewritten: output_tokens grows while a response streams, so a larger
# value is the more complete one. The input group (total, cache read, cache write) is filled only as a whole and only
# when the stored total is unknown, so a known total never gains parts that do not add up to it. Nothing is lowered
# and no row is added: a stored row whose cache-write split is unknown gains it when the transcript's two parts add up to
# the stored total (a NULL part makes the sum NULL, so nothing matches). Re-running ingest stays idempotent and an older copy of a transcript cannot undo a later run.
_UPGRADE = """UPDATE requests SET
    output_tokens = CASE WHEN :out IS NOT NULL AND (output_tokens IS NULL OR output_tokens < :out) THEN :out ELSE output_tokens END,
    input_tokens = CASE WHEN input_tokens IS NULL THEN :inp ELSE input_tokens END,
    cached_input_tokens = CASE WHEN input_tokens IS NULL THEN :cached ELSE cached_input_tokens END,
    cache_write_tokens = CASE WHEN input_tokens IS NULL THEN :write ELSE cache_write_tokens END,
    cache_write_5m_tokens = CASE WHEN cache_write_5m_tokens IS NULL AND cache_write_1h_tokens IS NULL
                                 AND (CASE WHEN input_tokens IS NULL THEN :write ELSE cache_write_tokens END) = :w5 + :w1 THEN :w5 ELSE cache_write_5m_tokens END,
    cache_write_1h_tokens = CASE WHEN cache_write_5m_tokens IS NULL AND cache_write_1h_tokens IS NULL
                                 AND (CASE WHEN input_tokens IS NULL THEN :write ELSE cache_write_tokens END) = :w5 + :w1 THEN :w1 ELSE cache_write_1h_tokens END
WHERE event_id = :id AND ((:out IS NOT NULL AND (output_tokens IS NULL OR output_tokens < :out))
    OR (input_tokens IS NULL AND :inp IS NOT NULL)
    OR (cache_write_5m_tokens IS NULL AND cache_write_1h_tokens IS NULL AND (CASE WHEN input_tokens IS NULL THEN :write ELSE cache_write_tokens END) = :w5 + :w1))"""
_UPGRADE_BATCH = 500  # statements per transaction: a re-ingest of a long history never holds the writer lock long


def _upgrade(events, home):
    """Complete already-stored rows of these events (see _UPGRADE); returns how many rows changed. Only events that
    pass ``sdk.validate`` are used, and only their normalised fields."""
    path = sdk.ledger_path(sources.hermes_home(home), AGENT)
    if not path.is_file():
        return 0
    params = []
    for event in events:
        try:
            e = sdk.validate(event)
        except ValueError:
            continue
        params.append({'id': e['event_id'], 'out': e['output_tokens'], 'inp': e['input_tokens'],
                       'cached': e['cached_input_tokens'], 'write': e['cache_write_tokens'],
                       'w5': e['cache_write_5m_tokens'], 'w1': e['cache_write_1h_tokens']})
    if not params:
        return 0
    changed, max_bytes = 0, sdk.max_ledger_bytes()
    with closing(core.connect_writer(path, max_bytes=max_bytes, retention_seconds=sdk.retention_window())) as db:
        for i in range(0, len(params), _UPGRADE_BATCH):
            with core.writer_transaction(db):
                for p in params[i:i + _UPGRADE_BATCH]:
                    changed += db.execute(_UPGRADE, p).rowcount
                if changed:
                    core.admit(db, path.resolve(), max_bytes, reserve=core.HEALTH_RESERVE)
        with suppress(OSError, sqlite3.Error):  # housekeeping only, as in sdk.record_many
            core.maintain(db, path.resolve(), max_bytes)
    return changed


def run(args):
    """CLI handler for ``tokenscope ingest claude-code``."""
    try:
        out = ingest(default_dir(args.claude_dir), args.home, args.since, args.dry_run)
    except (OSError, sqlite3.Error) as exc:
        print(f'tokenscope ingest claude-code: could not write ledger: {type(exc).__name__}', file=sys.stderr)
        return 2
    except ValueError:  # an invalid TOKENSCOPE_MAX_BYTES / TOKENSCOPE_RETENTION_SECONDS setting; fixed text, never event data
        print('tokenscope ingest claude-code: invalid TOKENSCOPE_MAX_BYTES or TOKENSCOPE_RETENTION_SECONDS setting',
              file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        skips = ', '.join(f'{k} {v}' for k, v in out['skipped'].items()) or 'none'
        print(f"files {out['files']}, calls {out['calls']}, written {out['written']}, "
              f"duplicates {out['duplicates']}, skipped: {skips}" + (' (dry run: nothing written)' if args.dry_run else ''))
    return 0


# --- tool results (report time, in memory only) ---------------------------------------------------------------

def _text(content):
    """(text, images) of a tool_result content: a string, or a list whose text parts are joined."""
    if isinstance(content, str):
        return content, 0
    parts = content if isinstance(content, list) else []
    return ('\n'.join(p['text'] for p in parts if type(p) is dict and type(p.get('text')) is str),
            sum(type(p) is dict and p.get('type') == 'image' for p in parts))


def _dump(v):
    try:
        return json.dumps(v)
    except (ValueError, RecursionError, TypeError):
        return ''


def load_tool_results(claude_dir, since=None, big_tokens=20_000, stats=None):
    """One dict per tool_result block, as ``sources.load_tool_results``: session, tool, chars, ts, later_calls
    (deduped assistant API calls after it in the same context, up to a compaction boundary), bounded (such a
    boundary exists), path (Read file_path, forward slashes), family (shell tools), unreferenced (results >=
    big_tokens: no later assistant text/tool input shares a distinctive identifier). A subagent is its own
    context (session = '<sessionId>:<agentId>'). ``stats`` (a Counter) gets 'images', 'corrupt_line', 'oversize_line', 'link'."""
    stats = Counter() if stats is None else stats
    out = []
    for path in transcripts(claude_dir, stats):
        ctx, uses, calls = {}, {}, set()  # ctx key -> [epoch, calls in epoch {epoch: n}]; tool_use id -> (name, path, family)
        agent = path.stem if path.parent.name == 'subagents' else ''
        pending, rows = {}, []  # ctx -> [(row, remaining ids, seen)]; (row, ctx, epoch, n_at_result)
        for obj in _lines(path, stats):
            kind, msg = obj.get('type'), obj.get('message')
            key = (_s(obj.get('sessionId')) or 'unknown', agent)  # not obj['agentId']: some user lines of a subagent file lack it
            st = ctx.setdefault(key, [0, Counter()])
            if kind == 'system' and obj.get('subtype') == COMPACT or obj.get('isCompactSummary') is True:
                st[0] += 1
            elif kind == 'assistant' and type(msg) is dict:
                content = msg.get('content')
                blocks = [b for b in content if type(b) is dict] if isinstance(content, list) else []
                for b in blocks:
                    if b.get('type') == 'tool_use' and type(b.get('id')) is str:
                        arg = b.get('input') if type(b.get('input')) is dict else {}
                        name = _s(b.get('name')) or 'unknown'
                        p = arg.get('file_path') if name == 'Read' else None
                        fam = command_family(arg.get('command')) if name in SHELLS else None
                        uses[b['id']] = (name, p.replace('\\', '/') if type(p) is str else None, fam)
                call = (_s(msg.get('id')), _s(obj.get('requestId')))
                if not ((_s(msg.get('model')) or '').startswith('<') or call == (None, None)) \
                        and (key, call) not in calls:
                    calls.add((key, call))
                    st[1][st[0]] += 1
                if pending.get(key):
                    text = ' '.join(_s(b.get('text')) or _dump(b.get('input')) for b in blocks
                                    if b.get('type') in ('text', 'tool_use')).replace('\\\\', '/').replace('\\', '/').lower()
                    words = _words(text)
                    for item in list(pending[key]):
                        item[2] = True
                        if item[1] & words:
                            item[0]['unreferenced'] = False
                            pending[key].remove(item)
            elif kind == 'user' and type(msg) is dict and isinstance(msg.get('content'), list):
                ts = _epoch(obj.get('timestamp'))
                for b in msg['content']:
                    if type(b) is not dict or b.get('type') != 'tool_result':
                        continue
                    text, images = _text(b.get('content'))
                    stats['images'] += images
                    name, p, fam = uses.get(_s(b.get('tool_use_id')), ('unknown', None, None))
                    if since is not None and (ts or 0) < since:
                        continue
                    row = dict(session=f'{key[0]}:{key[1]}' if key[1] else key[0], tool=name, chars=len(text), ts=ts,
                               later_calls=0, bounded=False, path=p)
                    if fam is not None:
                        row['family'] = fam
                    if len(text) // 4 >= big_tokens:
                        ids = set(distinctive(text))
                        row['unreferenced'] = None
                        if len(ids) >= 3:
                            pending.setdefault(key, []).append([row, ids, False])
                    rows.append((row, key, st[0], st[1][st[0]]))
        for item in (i for items in pending.values() for i in items):
            item[0]['unreferenced'] = None if not item[2] else True
        for row, key, epoch, n in rows:
            st = ctx[key]
            row['later_calls'] = st[1][epoch] - n
            row['bounded'] = st[0] > epoch
            out.append(row)
    return out
