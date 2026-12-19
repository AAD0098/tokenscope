"""`hermes plugins install` scans the whole repo; any HIGH finding turns the verdict to `caution` (shown as unsafe).

Smoke check mirroring one Hermes plugin-guard rule (`proc_access`, tools/skills_guard.py, plugin-guard-v17): a
process-introspection path under the proc filesystem is HIGH unless every leaf on the line is a benign read-only
one. It can drift from Hermes; the authority is `hermes plugins validate .` (expects `security scan — safe`).
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROC = re.compile('/' + r'proc/(?:self|\d+)(?:/([\w.-]*))?')
BENIGN = {'cgroup', 'mountinfo', 'mounts', 'stat', 'statm', 'status', 'limits', 'io', 'comm', 'cpuset',
          'sched', 'schedstat', 'oom_score'}
# Code outside tests/: Hermes keeps full severity there (docs and tests are stepped down a level).
CODE = {'.py', '.js', '.ts', '.sh', '.bash'}


@pytest.mark.skipif(not (ROOT / '.git').exists(), reason='needs a git checkout')
def test_no_high_proc_access_in_shipped_code():
    out = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    hits = []
    for rel in filter(None, out.split('\0')):
        if Path(rel).suffix not in CODE or rel.startswith('tests/'):
            continue
        for n, line in enumerate((ROOT / rel).read_text(encoding='utf-8', errors='replace').splitlines(), 1):
            leaves = [m[1] for m in PROC.finditer(line)]
            if leaves and not all(leaf in BENIGN for leaf in leaves):
                hits.append(f'{rel}:{n}: {line.strip()}')
    assert not hits, ('Hermes install scan (plugin-guard-v17 proc_access) flags these as HIGH, a caution verdict:\n'
                      + '\n'.join(hits))
