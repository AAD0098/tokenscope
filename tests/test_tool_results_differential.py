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
    assert want or seed  # at least some seeds produce rows (checked below)


def test_generator_produces_rows(tmp_path):
    total = 0
    for seed in range(10):
        home = tmp_path / f'h{seed}'
        home.mkdir()
        make(home / 'state.db', random.Random(seed), True, True)
        total += len(sources.load_tool_results(home, None, None, 3_000))
    assert total > 20
