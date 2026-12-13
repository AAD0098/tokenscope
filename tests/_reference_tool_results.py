"""Reference copy of sources.load_tool_results as it was before the single-pass rewrite (quadratic, one query per
session). Used only by tests/test_tool_results_differential.py to prove the rewrite returns the same rows."""
import json
import sqlite3

from tokenscope.sources import _each_state, _unreferenced, _words, command_family


def load_tool_results_reference(home, only=None, since=None, big_tokens=20_000):
    """One dict per tool result: session, tool, chars, ts, later_calls (assistant turns after it, stopping at a
    detected compression summary), bounded (such a boundary exists), path (read_file basename), unreferenced
    (heuristic, results >= big_tokens only: no later assistant text/tool args shares a distinctive identifier).
    Content is measured/compared in-process, never returned."""
    out = []
    for _, db in _each_state(home, only):
        try:
            args, fams = {}, {}  # tool_call id -> path argument (read_file) / command family (terminal)
            for tc, in db.execute("SELECT tool_calls FROM messages WHERE role='assistant' AND tool_calls IS NOT NULL"):
                try:
                    for call in json.loads(tc):
                        fn = call.get('function') or {}
                        if fn.get('name') == 'terminal':
                            a = fn.get('arguments')
                            a = json.loads(a or '{}') if isinstance(a, str) else a
                            fam = command_family((a or {}).get('command') if isinstance(a, dict) else None)
                            for key in filter(None, (call.get('id'), call.get('call_id'))):
                                fams[key] = fam
                        if fn.get('name') == 'read_file':
                            path = (json.loads(fn.get('arguments') or '{}') or {}).get('path')
                            if isinstance(path, str):
                                for key in filter(None, (call.get('id'), call.get('call_id'))):
                                    args[key] = path.replace('\\', '/')
                except (ValueError, TypeError, AttributeError):
                    continue
            cols = {r[1] for r in db.execute('PRAGMA table_info(messages)')}
            flag = '_compressed_summary' if '_compressed_summary' in cols else '0'
            act = 'active = 1' if 'active' in cols else '1 = 1'  # older schemas have no active column
            seq = {}
            for sid, role, name, cid, n, ts, mid, summ in db.execute(
                    f"SELECT session_id, role, tool_name, tool_call_id, length(content), timestamp, id, {flag} FROM messages "
                    f"WHERE {act} AND (role IN ('tool','assistant') OR {flag} = 1) ORDER BY session_id, timestamp, id"):
                seq.setdefault(sid, []).append(('boundary' if summ else role, name, cid, n or 0, ts, mid))
            big = {sid for sid, items in seq.items() if any(r == 'tool' and n // 4 >= big_tokens for r, _, _, n, *_ in items)}
            atext = {}
            for sid in big:
                for mid, c, tc in db.execute(f"SELECT id, content, tool_calls FROM messages WHERE session_id=? AND role='assistant' "
                                             f"AND {act}", (sid,)):
                    atext[mid] = _words(((c or '') + ' ' + (tc or '')).replace('\\\\', '/').replace('\\', '/').lower())
            unref = {}  # (sid, index) -> bool|None; later words accumulate once per session, newest first
            for sid in big:
                later, seen = set(), False
                for k in range(len(seq[sid]) - 1, -1, -1):
                    role, _, _, n, _, mid = seq[sid][k]
                    if role == 'assistant':
                        later |= atext.get(mid, set())
                        seen = True
                    elif role == 'tool' and n // 4 >= big_tokens:
                        content = db.execute('SELECT content FROM messages WHERE id=?', (mid,)).fetchone()[0]
                        unref[sid, k] = _unreferenced(content, later) if seen else None
            for sid, items in seq.items():
                for k, (role, name, cid, n, ts, mid) in enumerate(items):
                    if role != 'tool' or not name or (since is not None and (ts or 0) < since):
                        continue
                    rest = items[k + 1:]
                    cut = next((j for j, it in enumerate(rest) if it[0] == 'boundary'), None)
                    later = sum(it[0] == 'assistant' for it in (rest if cut is None else rest[:cut]))
                    row = dict(session=sid, tool=name, chars=n, ts=ts, later_calls=later, bounded=cut is not None,
                               path=args.get(cid))
                    if name == 'terminal':
                        row['family'] = fams.get(cid, 'other')
                    if n // 4 >= big_tokens:
                        row['unreferenced'] = unref.get((sid, k))
                    out.append(row)
        except sqlite3.Error:
            continue
    return out
