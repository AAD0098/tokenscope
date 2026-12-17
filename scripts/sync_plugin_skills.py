"""Copy plugins/shared-skills/<name>/SKILL.md into both plugin packages (the one source of truth is shared-skills).

    python scripts/sync_plugin_skills.py          # write the copies
    python scripts/sync_plugin_skills.py --check  # exit 1 if a copy differs or is missing (also run by the tests)
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'plugins' / 'shared-skills'
TARGETS = (ROOT / 'plugins' / 'claude-code' / 'skills', ROOT / 'plugins' / 'codex' / 'skills')


def drift(write=False):
    bad = []
    for src in sorted(SOURCE.glob('*/SKILL.md')):
        want = src.read_bytes()
        for target in TARGETS:
            dest = target / src.parent.name / 'SKILL.md'
            if not dest.is_file() or dest.read_bytes() != want:
                bad.append(dest.relative_to(ROOT).as_posix())
                if write:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(want)
    return bad


if __name__ == '__main__':
    changed = drift(write='--check' not in sys.argv)
    for name in changed:
        print(('differs: ' if '--check' in sys.argv else 'wrote: ') + name)
    sys.exit(1 if changed and '--check' in sys.argv else 0)
