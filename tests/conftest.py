import os
import sys
from pathlib import Path

import pytest

# The repo root is the Hermes plugin, so it has an __init__.py and pytest collects it as a package.
# Its setup would import that entry file under the name ``tokenscope`` and shadow the real package
# when a single test file runs on its own. Import the real package first so the name is taken.
_REPO = str(Path(__file__).resolve().parents[1])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
import tokenscope  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _no_git_env(monkeypatch):
    """Tests shell out to git in temp repos; an inherited GIT_DIR/GIT_* (pytest run from a git hook or worktree
    wrapper) would point them at the wrong repo and fail with status 128."""
    for k in [k for k in os.environ if k.upper().startswith('GIT_')]:
        monkeypatch.delenv(k)


@pytest.fixture(autouse=True)
def _scan_cache_off():
    """The dashboard routes switch the shared scan cache on for their process; no test may inherit it."""
    yield
    for m in [m for k, m in list(sys.modules.items()) if k.endswith('tokenscope.sources') or k == 'tokenscope.sources']:
        if hasattr(m, 'SCAN_TTL'):
            m.SCAN_TTL = 0
            m._scan.clear()
            m._scan_locks.clear()
