import os
import re
import subprocess
import sys

import pytest


@pytest.mark.parametrize(('command', 'description'), [
    ('stats', 'summarize recorded token usage'),
    ('status', 'show ledger and observer status'),
    ('doctor', 'check ledger integrity and journal mode'),
    ('task', 'inspect or export requests for a task'),
    ('pilot-check', 'compare recorded Hermes sessions with ledger coverage'),
])
def test_top_level_help_explains_command(command, description):
    run = subprocess.run(
        [sys.executable, '-m', 'tokenscope', '--help'],
        check=True, capture_output=True, text=True, timeout=10,
        env={**os.environ, 'COLUMNS': '100'},
    )
    assert re.search(rf'^\s{{4}}{re.escape(command)}\s+{re.escape(description)}$', run.stdout, flags=re.M)
    assert run.stderr == ''
