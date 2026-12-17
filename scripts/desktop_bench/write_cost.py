"""Per-row writer cost with vs without requests_started, observer pragmas, one txn per row, paired+interleaved.
usage: write_cost.py REPO SCRATCH_DIR [prefill] [rows] [trials]"""
import os
import random
import sqlite3
import statistics
import sys
import time
from pathlib import Path

repo, scratch = sys.argv[1], Path(sys.argv[2])
prefill = int(sys.argv[3]) if len(sys.argv) > 3 else 100_000
rows = int(sys.argv[4]) if len(sys.argv) > 4 else 300
trials = int(sys.argv[5]) if len(sys.argv) > 5 else 8
sys.path.insert(0, repo)
from tokenscope import core  # noqa: E402

INSERT = f"INSERT INTO requests VALUES ({','.join('?' * 21)})"


def row(i, t):
    return (f'e{i}-{random.random()}', f'r{i}', 'main', 'success', f's{i % 50}', None, None, 'p', 'm', None, None,
            t, t + 1, 0, None, None, 100, 5, 90, 0, None)


def make(path, indexed):
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    for s in core.SCHEMA.strip().split(';')[:-1]:
        db.execute(s)
    t0 = 1.7e9
    db.executemany(INSERT, (row(i, t0 + i * 10) for i in range(prefill)))
    if indexed:
        db.execute(core.REQUEST_INDEX)
    db.commit()
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    db.close()


def per_row_us(path, start):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA cache_spill=OFF')
    t = time.perf_counter()
    for i in range(rows):
        db.execute('BEGIN IMMEDIATE')
        db.execute(INSERT, row(start + i, 1.7e9 + (prefill + start + i) * 10))
        db.execute('COMMIT')
    dt = time.perf_counter() - t
    db.close()
    return dt / rows * 1e6


scratch.mkdir(parents=True, exist_ok=True)
a, b = scratch / 'wc_plain.sqlite3', scratch / 'wc_index.sqlite3'
make(a, False)
make(b, True)
res = {'plain': [], 'index': []}
for k in range(trials):
    order = [('plain', a), ('index', b)] if k % 2 == 0 else [('index', b), ('plain', a)]
    for name, p in order:
        res[name].append(per_row_us(p, 10_000_000 + k * rows))
for name, v in res.items():
    print(f'{name}: median {statistics.median(v):.0f} us/row  min {min(v):.0f}  max {max(v):.0f}  (n={len(v)} x {rows} rows)')
diff = [i - p for i, p in zip(res['index'], res['plain'])]
print(f'paired diff index-plain: median {statistics.median(diff):+.0f} us/row')
for p in (a, b):
    for suffix in ('', '-wal', '-shm'):
        try:
            os.remove(str(p) + suffix)
        except OSError:
            pass
