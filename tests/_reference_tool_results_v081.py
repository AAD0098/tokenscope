"""Frozen copy of sources._load_tool_results as released in v0.8.1 (walks every session's assistant rows, whatever
the window). tests/test_tool_results_differential.py proves the windowed rewrite returns exactly the same rows,
including results whose tool call sits in another session."""
import itertools
import json
import sqlite3

from tokenscope.sources import _each_state, _unreferenced, _words, command_family


def load_tool_results_v081(home, only=None, since=None, big_tokens=20_000):
    """One dict per tool result: session, tool, chars, ts, later_calls (assistant turns after it, stopping at a
    detected compression summary), bounded (such a boundary exists), path (read_file basename), unreferenced
    (heuristic, results >= big_tokens only: no later assistant text/tool args shares a distinctive identifier).
    Content is measured/compared in-process, never returned."""
    out = []
    for _, db in _each_state(home, only):
        try:
            cols = {r[1] for r in db.execute('PRAGMA table_info(messages)')}
            flag = '_compressed_summary' if '_compressed_summary' in cols else '0'
            act = 'active = 1' if 'active' in cols else '1 = 1'  # older schemas have no active column
            seq = {}
            for sid, role, name, cid, n, ts, mid, summ in db.execute(
                    f"SELECT session_id, role, tool_name, tool_call_id, length(content), timestamp, id, {flag} FROM messages "
                    f"WHERE {act} AND (role IN ('tool','assistant') OR {flag} = 1) ORDER BY session_id, timestamp, id"):
                seq.setdefault(sid, []).append(('boundary' if summ else role, name, cid, n or 0, ts, mid))
            big = {sid for sid, items in seq.items() if any(r == 'tool' and n // 4 >= big_tokens for r, _, _, n, *_ in items)}
            # ONE ordered walk over the assistant rows (messages has no session_id index, so a query per session would
            # rescan the whole table each time). The sorter only carries (session_id, id, active); each row's text is then
            # fetched by primary key, and `content` only for sessions that have a big result, so no message text sits in
            # SQLite's sort buffer or temp files and only ONE session's word sets are held in memory.
            args, fams = {}, {}  # (session, tool_call id) -> path (read_file) / command family (terminal)
            args_any, fams_any = {}, {}  # same, by call id alone: fallback when a result's call sits in another session
            fix = []  # (row, tool_call_id): path/family are filled once every session was read
            built = {}  # session -> its result rows; emitted in session order after all DB work succeeded

            def build(sid, items, atext):
                # One backward pass per session (was a slice + scan per tool result, quadratic): assistant turns after
                # each result up to the next compression boundary, and the 'unreferenced' words accumulated newest first.
                rows, later_n, cut, later, seen = [], 0, False, set(), False
                for k in range(len(items) - 1, -1, -1):
                    role, name, cid, n, ts, mid = items[k]
                    if role == 'boundary':
                        later_n, cut = 0, True
                    elif role == 'assistant':
                        later_n += 1
                        later |= atext.get(mid, set())
                        seen = True
                    elif role == 'tool' and name and not (since is not None and (ts or 0) < since):
                        row = dict(session=sid, tool=name, chars=n, ts=ts, later_calls=later_n, bounded=cut, path=None)
                        if name == 'terminal':
                            row['family'] = 'other'
                        fix.append((row, cid))
                        if n // 4 >= big_tokens:
                            content = db.execute('SELECT content FROM messages WHERE id=?', (mid,)).fetchone()[0]
                            row['unreferenced'] = _unreferenced(content, later) if seen else None
                        rows.append(row)
                rows.reverse()
                built[sid] = rows

            def calls(sid, tc):
                try:
                    for call in json.loads(tc):
                        fn = call.get('function') or {}
                        keys = list(filter(None, (call.get('id'), call.get('call_id'))))
                        if fn.get('name') == 'terminal':
                            a = fn.get('arguments')
                            a = json.loads(a or '{}') if isinstance(a, str) else a
                            fam = command_family((a or {}).get('command') if isinstance(a, dict) else None)
                            for key in keys:
                                fams[sid, key] = fams_any[key] = fam
                        if fn.get('name') == 'read_file':
                            path = (json.loads(fn.get('arguments') or '{}') or {}).get('path')
                            if isinstance(path, str):
                                for key in keys:
                                    args[sid, key] = args_any[key] = path.replace('\\', '/')
                except (ValueError, TypeError, AttributeError):
                    return

            fetch_all = 'SELECT content, tool_calls FROM messages WHERE id=?'
            fetch_calls = 'SELECT NULL, tool_calls FROM messages WHERE id=?'
            for sid, group in itertools.groupby(
                    db.execute(f"SELECT session_id, id, {act} FROM messages WHERE role='assistant' ORDER BY session_id, id"),
                    key=lambda r: r[0]):
                atext = {}
                for _, mid, active in group:
                    c, tc = db.execute(fetch_all if sid in big else fetch_calls, (mid,)).fetchone()
                    if sid in big and active:  # an inactive row's text never counts as "later"; its calls still resolve results
                        atext[mid] = _words(((c or '') + ' ' + (tc or '')).replace('\\\\', '/').replace('\\', '/').lower())
                    if tc is not None:
                        calls(sid, tc)
                if sid in seq:
                    build(sid, seq[sid], atext)
            for sid, items in seq.items():  # sessions with no assistant row (tool-only): nothing to look up
                if sid not in built:
                    build(sid, items, {})
            for row, cid in fix:
                key = row['session'], cid
                row['path'] = args.get(key, args_any.get(cid))
                if 'family' in row:
                    row['family'] = fams.get(key, fams_any.get(cid, 'other'))
            for sid in seq:
                out.extend(built[sid])
        except sqlite3.Error:
            continue
    return out
