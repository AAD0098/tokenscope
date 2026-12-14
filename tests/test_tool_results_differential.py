"""The single-pass sources.load_tool_results must return exactly what the original per-session implementation did,
on randomised message tables (compression boundaries, inactive rows, big results, `since`, older schemas)."""
import json
import random
import sqlite3

import pytest

from _reference_tool_results import load_tool_results_reference
from tokenscope import sources

WORDS = ['alpha', 'beta', 'a1b2c3d4e5f6g7', 'file-12345.txt', 'main.py', 'util_lib.rs', 'ticket-98765', 'plain', 'text']


def make(path, rng, active_col, summary_col):
    cols = 'session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp'
    cols += ', _compressed_summary INTEGER DEFAULT 0' if summary_col else ''
    cols += ', active INTEGER DEFAULT 1' if active_col else ''
    with sqlite3.connect(path) as c:
        c.execute(f'CREATE TABLE messages ({cols}, id INTEGER PRIMARY KEY AUTOINCREMENT)')
        n = 0
        for s in range(rng.randint(1, 5)):
            sid = f's{s}'
            for i in range(rng.randint(1, 40)):
                n += 1
                kind = rng.choice(['assistant', 'assistant', 'tool', 'tool', 'user', 'boundary'])
                cid = f'{sid}-c{i}'
                text = ' '.join(rng.choice(WORDS) for _ in range(rng.randint(0, 30)))
                ts = 1000 + n if rng.random() > 0.05 else None
                extra = {}
                if kind == 'assistant':
                    calls = []
                    for j in range(rng.randint(0, 2)):
                        name = rng.choice(['read_file', 'terminal', 'other'])
                        arg = {'path': 'C:\\dir\\' + rng.choice(WORDS)} if name == 'read_file' else {'command': rng.choice(['git status', 'ls', 'pytest'])}
                        calls.append({'id': f'{sid}-c{rng.randint(0, 40)}', 'function': {'name': name, 'arguments': json.dumps(arg)}})
                    row = (sid, 'assistant', text, None, json.dumps(calls) if calls else None, None, ts)
                elif kind == 'tool':
                    big = rng.random() < 0.3
                    row = (sid, 'tool', (text + ' x' * (40_000 if big else 5)), cid, None, rng.choice(['read_file', 'terminal', 'mcp__x__y', None]), ts)
                elif kind == 'boundary':
                    row = (sid, 'user', 'summary', None, None, None, ts)
                    extra['_compressed_summary'] = 1
                else:
                    row = (sid, 'user', text, None, None, None, ts)
                if not summary_col:
                    extra.pop('_compressed_summary', None)
                if active_col:
                    extra['active'] = 0 if rng.random() < 0.15 else 1
                names = cols.split(',')[0:7]
                keys = [k.strip().split()[0] for k in names] + list(extra)
                c.execute(f'INSERT INTO messages ({", ".join(keys)}) VALUES ({", ".join("?" * len(keys))})', (*row, *extra.values()))


@pytest.mark.parametrize('seed', range(40))
def test_matches_reference(tmp_path, seed):
    rng = random.Random(seed)
    home = tmp_path / 'h'
    home.mkdir()
    make(home / 'state.db', rng, active_col=seed % 4 != 0, summary_col=seed % 5 != 0)
    since = None if seed % 3 else 1000 + rng.randint(1, 60)
    for big in (20_000, 3_000):
        want = load_tool_results_reference(home, None, since, big)
        got = sources.load_tool_results(home, None, since, big)
        assert got == want


def make_cross(path, rng, sessions=12, odd=False):
    """Sessions spread over time whose tool calls may sit in ANOTHER session (compression continuations, copied
    histories), with colliding call ids, inactive rows and big results: the windowed loader must resolve paths and
    families exactly as v0.8.1 did."""
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp, '
                  '_compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1, id INTEGER PRIMARY KEY AUTOINCREMENT)')
        ts, pool = 1000, []
        cmds = ['git log', 'pytest -q', 'ls', 'cd repo && git status | head', "bash -c 'npm test'", 'FOO=1 sudo make',
                'echo "unterminated', 'powershell -Command "Get-ChildItem"', 'for f in *; do done', 'x' * 4100,
                r'C:\\tools\\rg.exe -n foo', 'python -m pytest; rm -rf build']
        for s in range(sessions):
            sid = f's{rng.randint(0, 99):02d}x{s}'  # ids not in time order
            if odd and rng.random() < 0.15:
                sid = rng.choice([None, s, f'é{s}'])  # NULL, integer and non-ASCII session ids
            for i in range(rng.randint(2, 30)):
                ts += rng.randint(1, 50)
                kind = rng.choice(['assistant', 'assistant', 'tool', 'tool', 'boundary', 'user'])
                active = 0 if rng.random() < 0.1 else 1
                if kind == 'assistant':
                    calls = []
                    for _ in range(rng.randint(0, 3)):
                        cid = rng.choice(pool) if pool and rng.random() < 0.3 else f'c{rng.randint(0, 400)}'
                        if odd and rng.random() < 0.1:
                            cid = rng.choice([rng.randint(0, 50), f'c"{rng.randint(0, 9)}', f'cé{rng.randint(0, 9)}', 'a/b'])
                        pool.append(cid)
                        name = rng.choice(['read_file', 'terminal', 'web', 'read_file'])
                        arg = {'path': 'D:\\r\\' + rng.choice(WORDS)} if name == 'read_file' else {'command': rng.choice(cmds)}
                        calls.append({'id' if rng.random() < 0.8 else 'call_id': cid, 'function': {'name': name, 'arguments': json.dumps(arg)}})
                    text = ' '.join(rng.choice(WORDS) for _ in range(rng.randint(0, 20)))
                    c.execute('INSERT INTO messages (session_id, role, content, tool_calls, timestamp, active) VALUES (?,?,?,?,?,?)',
                              (sid, 'assistant', text, json.dumps(calls) if calls else None, ts, active))
                elif kind == 'tool':
                    cid = rng.choice(pool) if pool and rng.random() < 0.7 else f'c{rng.randint(0, 400)}'
                    big = rng.random() < 0.2
                    text = ' '.join(rng.choice(WORDS) for _ in range(30)) + ' y' * (30_000 if big else 3)
                    c.execute('INSERT INTO messages (session_id, role, content, tool_call_id, tool_name, timestamp, active) '
                              'VALUES (?,?,?,?,?,?,?)', (sid, 'tool', text, cid, rng.choice(['read_file', 'terminal', 'mcp__a__b']),
                                                         ts if rng.random() > 0.03 else None, active))
                    if odd and rng.random() < 0.05:
                        c.execute('UPDATE messages SET tool_name = NULL WHERE id = last_insert_rowid()')
                elif kind == 'boundary':
                    c.execute('INSERT INTO messages (session_id, role, content, timestamp, _compressed_summary) VALUES (?,?,?,?,1)',
                              (sid, 'user', 'summary', ts))
                else:
                    c.execute('INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)', (sid, 'user', 'hi', ts))
        return ts


@pytest.mark.parametrize('seed', range(40))
def test_windowed_scan_matches_v081_with_cross_session_calls(tmp_path, seed):
    from _reference_tool_results_v081 import load_tool_results_v081
    rng = random.Random(seed)
    home = tmp_path / 'h'
    home.mkdir()
    last = make_cross(home / 'state.db', rng, odd=seed >= 20)  # 20 seeds of clean data, 20 with dirty ids/names
    def consumed(rows):  # `path` is read only for read-tool results (attrib.py, optimise.py); every other field exactly
        return [r if r['tool'] in sources.READ_TOOLS else {k: v for k, v in r.items() if k != 'path'} for r in rows]
    for since in (None, 0, 1000 + (last - 1000) // 2, last - 200, last - 10, last + 1):
        for big in (20_000, 3_000):
            new, old = sources._load_tool_results(home, None, since, big), load_tool_results_v081(home, None, since, big)
            assert consumed(new) == consumed(old), (since, big)


def test_windowed_scan_skips_sessions_outside_the_window(tmp_path, monkeypatch):
    """A 1-day window must not fetch every historical assistant row (v0.8.1 did one point query per row)."""
    home = tmp_path / 'h'
    home.mkdir()
    last = make_cross(home / 'state.db', random.Random(7), sessions=60)
    n = []
    real = sqlite3.connect

    def counting(*a, **k):
        db = real(*a, **k)
        db.set_trace_callback(lambda s: n.append(s) if 'FROM messages WHERE id=' in s else None)
        return db
    monkeypatch.setattr(sqlite3, 'connect', counting)
    sources._load_tool_results(home, None, last - 60)
    narrow = len(n)
    n.clear()
    sources._load_tool_results(home, None, None)
    assert narrow * 5 < len(n), (narrow, len(n))


def test_generator_produces_rows(tmp_path):
    total = 0
    for seed in range(10):
        home = tmp_path / f'h{seed}'
        home.mkdir()
        make(home / 'state.db', random.Random(seed), True, True)
        total += len(sources.load_tool_results(home, None, None, 3_000))
    assert total > 20
