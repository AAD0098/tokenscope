"""Install the built wheel or sdist into a fresh virtual environment and check what users actually get (stdlib only).

    python scripts/check_dist.py dist/tokenscope_ai-0.8.1-py3-none-any.whl
    python scripts/check_dist.py dist/tokenscope_ai-0.8.1.tar.gz

Checks, in a scratch directory outside the repository (so nothing is imported from the checkout):
* the wheel metadata: distribution `tokenscope-ai`, the version in pyproject.toml, no runtime dependencies, Python
  >= 3.11, and only the `tokenscope` package inside;
* a wheel installs with `--no-index` (no package index reachable, so no dependency can be fetched -- and nothing named
  `tokenscope` from PyPI, which is an unrelated project);
* `import tokenscope` resolves inside the new environment, and `tokenscope --version` reports the version;
* the synthetic demo, `profile`, `waste`, `today` and `doctor` run against that demo;
* uninstall removes the package and the command and leaves the demo data alone.
Exits non-zero with a message on the first failure.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import venv
import zipfile
from email.parser import Parser
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parent.parent
DIST = 'tokenscope-ai'


def fail(message) -> NoReturn:
    sys.exit(f'check_dist: {message}')


def expected_version():
    with open(ROOT / 'pyproject.toml', 'rb') as fh:
        return tomllib.load(fh)['project']['version']


def check_wheel_metadata(wheel, version):
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        meta_name = next((n for n in names if n.endswith('.dist-info/METADATA')), None)
        if not meta_name:
            fail(f'{wheel.name} has no METADATA')
        meta = Parser().parsestr(zf.read(meta_name).decode('utf-8'))
        ep_name = meta_name.replace('METADATA', 'entry_points.txt')
        entry_points = zf.read(ep_name).decode('utf-8') if ep_name in names else ''
    if meta['Name'] != DIST or meta['Version'] != version:
        fail(f"metadata says {meta['Name']} {meta['Version']}, expected {DIST} {version}")
    if meta.get_all('Requires-Dist'):
        fail(f"unexpected runtime dependencies: {meta.get_all('Requires-Dist')}")
    if meta['Requires-Python'] != '>=3.11':
        fail(f"Requires-Python is {meta['Requires-Python']!r}")
    if meta['License-Expression'] != 'Apache-2.0':
        fail(f"License-Expression is {meta['License-Expression']!r}")
    tops = {n.split('/', 1)[0] for n in names if not n.split('/', 1)[0].endswith('.dist-info')}
    if tops != {'tokenscope'}:
        fail(f'wheel ships {sorted(tops)}, expected only tokenscope/')
    if 'tokenscope = tokenscope.cli:main' not in entry_points:
        fail('the tokenscope console script is missing')
    print(f'ok   wheel metadata: {DIST} {version}, no Requires-Dist, only tokenscope/')


def run(argv, cwd, env, ok=(0,)):
    proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if proc.returncode not in ok:
        fail(f'{" ".join(map(str, argv))} exited {proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}')
    return proc.stdout


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        fail('usage: check_dist.py <wheel-or-sdist>')
    artifact = Path(args[0]).resolve()
    version = expected_version()
    is_wheel = artifact.suffix == '.whl'
    if is_wheel:
        check_wheel_metadata(artifact, version)
    elif not artifact.name.endswith('.tar.gz'):
        fail(f'{artifact.name} is neither a wheel nor an sdist')

    scratch = Path(tempfile.mkdtemp(prefix='tokenscope-dist-'))
    try:
        env_dir = scratch / 'venv'
        venv.EnvBuilder(with_pip=True).create(env_dir)
        bindir = env_dir / ('Scripts' if os.name == 'nt' else 'bin')
        py = bindir / ('python.exe' if os.name == 'nt' else 'python')
        exe = bindir / ('tokenscope.exe' if os.name == 'nt' else 'tokenscope')
        env = {k: v for k, v in os.environ.items() if not k.startswith(('PYTHON', 'PIP_', 'VIRTUAL_ENV', 'TOKENSCOPE'))}
        env.update(HOME=str(scratch), USERPROFILE=str(scratch), HERMES_HOME=str(scratch / 'hermes'), PYTHONUTF8='1')
        work = scratch / 'work'
        work.mkdir()
        pip = [str(py), '-m', 'pip', 'install', '--disable-pip-version-check', '-q']
        # A wheel needs nothing from an index. An sdist needs its build backend (setuptools), which pip fetches into an
        # isolated build environment; the installed result must still pull in nothing.
        run(pip + (['--no-index'] if is_wheel else []) + [str(artifact)], work, env)
        frozen = run([str(py), '-m', 'pip', 'list', '--format=freeze', '--disable-pip-version-check'], work, env)
        installed = {line.split('==')[0].lower() for line in frozen.split()} - {'pip', 'setuptools'}
        if installed != {DIST}:
            fail(f'the environment holds {sorted(installed)}, expected only {DIST}')
        where = run([str(py), '-c', 'import tokenscope, pathlib; print(pathlib.Path(tokenscope.__file__).resolve())'],
                    work, env).strip()
        if not Path(where).is_relative_to(env_dir.resolve()):
            fail(f'import tokenscope resolved outside the new environment: {where}')
        print(f'ok   installed {artifact.name}: only {DIST} in the environment; import tokenscope from site-packages')

        out = run([str(exe), '--version'], work, env).strip()
        if out != f'tokenscope {version}':
            fail(f'tokenscope --version printed {out!r}')
        print(f'ok   {out}')
        run([str(exe), 'demo', '--out', 'demo'], work, env)
        for command in (['profile'], ['waste'], ['today']):
            text = run([str(exe), *command, '--home', 'demo'], work, env)
            if not text.strip():
                fail(f'tokenscope {command[0]} printed nothing')
        ledger = work / 'demo' / 'tokenscope' / 'ledger.sqlite3'
        if not ledger.is_file():
            ledgers = sorted(str(p.relative_to(work)) for p in (work / 'demo').rglob('ledger.sqlite3'))
            fail(f'demo ledger not where expected; found {ledgers}')
        # doctor exits 1 when the journal mode is not WAL, which a demo ledger (never opened by the observer) is not.
        health = json.loads(run([str(exe), '--db', str(ledger), 'doctor'], work, env, ok=(0, 1)))
        if health.get('integrity') != 'ok':
            fail(f'doctor reports {health}')
        print('ok   demo, profile, waste, today and doctor ran on the synthetic demo')

        run([str(py), '-m', 'pip', 'uninstall', '-y', '-q', DIST], work, env)
        if exe.exists() or (env_dir / 'Lib' / 'site-packages' / 'tokenscope').exists() or list(env_dir.glob('lib/python*/site-packages/tokenscope')):
            fail('uninstall left the package or the command behind')
        if not ledger.is_file():
            fail('uninstall removed the demo data')
        print('ok   uninstall removed the package and command; demo data untouched')
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == '__main__':
    main()
