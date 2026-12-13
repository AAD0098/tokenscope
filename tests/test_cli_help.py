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


@pytest.mark.parametrize('command', [['counterfactual'], ['route', 'simulate'], ['route', 'recommend'], ['cache-sim'], ['compress-experiment', 'plan'], ['compress-experiment', 'run'],
                                     ['compress-experiment', 'report'], ['compress-experiment', 'list']])
def test_new_command_help_renders(command):
    # argparse %-formats help strings: a bare % only fails on some Python builds, so render every new command's help
    run = subprocess.run([sys.executable, '-m', 'tokenscope', *command, '--help'],
                         capture_output=True, text=True, timeout=10)
    assert run.returncode == 0 and run.stderr == '' and '--home' in run.stdout
