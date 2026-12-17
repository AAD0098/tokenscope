"""Time _load_tool_results (7 d) in this fresh process with process I/O counters (Windows, via ctypes).
usage: io_tools.py REPO HOME [days]"""
import ctypes
import ctypes.wintypes as w
import os
import sys
import time
from pathlib import Path

repo, home = sys.argv[1], Path(sys.argv[2])
days = float(sys.argv[3]) if len(sys.argv) > 3 else 7
sys.path.insert(0, repo)
from tokenscope import sources  # noqa: E402
import sqlite3  # noqa: E402
print('sqlite', sqlite3.sqlite_version)


class IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ('ReadOps', 'WriteOps', 'OtherOps', 'ReadBytes', 'WriteBytes', 'OtherBytes')]


k32 = ctypes.windll.kernel32
k32.GetCurrentProcess.restype = w.HANDLE
k32.GetProcessIoCounters.argtypes = [w.HANDLE, ctypes.POINTER(IO)]
k32.GetProcessIoCounters.restype = w.BOOL


def io():
    c = IO()
    assert k32.GetProcessIoCounters(k32.GetCurrentProcess(), ctypes.byref(c))
    return c.ReadOps, c.ReadBytes


db = home / 'state.db'
print(f'state.db {db.stat().st_size / 1e6:.0f} MB  wal {os.path.getsize(str(db) + "-wal") / 1e6 if os.path.exists(str(db) + "-wal") else 0:.0f} MB')
import collections  # noqa: E402
per = collections.Counter()
last = [None, *io()]
_connect = sqlite3.connect


def connect(*a, **k):
    c = _connect(*a, **k)

    def tr(sql):
        o, b = io()
        if last[0] is not None:
            per[last[0]] += b - last[2]
        s = ' '.join(sql.split())
        last[:] = [('seq-per-session' if 'timestamp >= ?' in s and 'session_id IS ?' in s else
                    'assistant-per-session' if "role = 'assistant'" in s and 'session_id IS ?' in s else
                    'sessions-since' if 'WITH RECURSIVE' in s else s[:70]), o, b]
    c.set_trace_callback(tr)
    return c


sqlite3.connect = connect
o0, b0 = io()
t = time.perf_counter()
now = float(os.environ.get('TS_NOW', time.time()))
rows = sources._load_tool_results(home, ['default'], now - days * 86400)
dt = time.perf_counter() - t
o1, b1 = io()
cpu = time.process_time()
o, b = io()
if last[0] is not None:
    per[last[0]] += b - last[2]
for k, v in per.most_common(6):
    print(f'   {v / 1e6:8.1f} MB  {k}')
print(f'rows={len(rows)} wall={dt:.3f}s cpu={cpu:.3f}s read_ops={o1 - o0} read_MB={(b1 - b0) / 1e6:.1f}')
