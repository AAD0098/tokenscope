"""Install-by-anyone guarantees: repo root is a valid Hermes plugin, home resolution, alert switch, no sys.path leak."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

from tokenscope import alert, cli, sources

ROOT = Path(__file__).resolve().parents[1]


def test_repo_root_is_a_hermes_plugin():
    manifest = (ROOT / 'plugin.yaml').read_text(encoding='utf-8')
    assert re.search(r'^name: tokenscope\s*$', manifest, re.M)
    hooks = set(re.findall(r'^  - (\w+)\s*$', manifest, re.M))
    assert {'post_api_request', 'api_request_error', 'post_auxiliary_call', 'pre_llm_call', 'pre_api_request'} <= hooks
    assert 'def register(ctx)' in (ROOT / '__init__.py').read_text(encoding='utf-8')
    assert (ROOT / 'dashboard' / 'manifest.json').is_file() and (ROOT / 'desktop' / 'plugin.js').is_file()


def test_requires_hermes_is_a_semver_floor():
    """Plugin catalog rule 14: a SemVer floor (never CalVer), declared in plugin.yaml so older Hermes enforces it."""
    floor = re.search(r'^requires_hermes: "([^"]+)"\s*$', (ROOT / 'plugin.yaml').read_text(encoding='utf-8'), re.M)
    assert floor and re.fullmatch(r'>=\d+\.\d+\.\d+', floor[1])
    assert int(floor[1][2:].split('.')[0]) < 2000  # not a CalVer year
    entry = (ROOT / 'docs' / 'catalog-submission.md').read_text(encoding='utf-8')
    assert f'requires_hermes: "{floor[1]}"' in entry
    major, minor = floor[1][2:].split('.')[:2]
    assert f'Hermes-v{major}.{minor}%2B' in (ROOT / 'README.md').read_text(encoding='utf-8')


def test_versions_agree():
    py = re.search(r'^version = "([^"]+)"', (ROOT / 'pyproject.toml').read_text(encoding='utf-8'), re.M)[1]
    plug = re.search(r'^version: "([^"]+)"', (ROOT / 'plugin.yaml').read_text(encoding='utf-8'), re.M)[1]
    dash = json.loads((ROOT / 'dashboard' / 'manifest.json').read_text(encoding='utf-8'))['version']
    assert py == plug == dash
    # The agent plugins may lead the repo: they name the release that first ships `tokenscope hook`. Never behind it.
    market = json.loads((ROOT / '.claude-plugin' / 'marketplace.json').read_text(encoding='utf-8'))
    versions = {json.loads((ROOT / m).read_text(encoding='utf-8'))['version']
                for m in ('plugins/claude-code/.claude-plugin/plugin.json', 'plugins/codex/plugin.json')}
    versions.add(market['plugins'][0]['version'])
    assert len(versions) == 1 and tuple(map(int, versions.pop().split('.'))) >= tuple(map(int, py.split('.')))
    entry = (ROOT / 'docs' / 'catalog-submission.md').read_text(encoding='utf-8')
    assert f'version: "{plug}"' in entry  # the draft catalog entry labels the same code


def test_pyproject_does_not_look_like_a_python_dependency_to_hermes():
    """Hermes' installer (pm.plugin_declarations) treats build-system, extras, dependency groups or dependencies as
    Python deps needing consent, so `hermes plugins install --enable` would leave the plugin disabled."""
    import tomllib
    doc = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    project = doc['project']
    assert 'build-system' not in doc
    assert not project.get('dependencies') and not any(project.get('optional-dependencies', {}).values())
    assert not any(doc.get('dependency-groups', {}).values())
    uv = doc.get('tool', {}).get('uv', {})
    assert uv.get('package') is not True and not uv.get('dev-dependencies')
    assert project['scripts']['tokenscope'] == 'tokenscope.cli:main'


def test_no_top_level_lab_package():
    assert not (ROOT / 'lab').exists() and (ROOT / 'tokenscope' / 'lab' / '__init__.py').is_file()


def test_hermes_home_resolution(tmp_path, monkeypatch):
    for k in ('TOKENSCOPE_HOME', 'HERMES_HOME', 'LOCALAPPDATA'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'user')
    assert sources.hermes_home() == tmp_path / 'user' / '.hermes'  # Linux/macOS default
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    assert sources.hermes_home() == tmp_path / 'user' / '.hermes'  # no Windows install there
    (tmp_path / 'local' / 'hermes').mkdir(parents=True)
    assert sources.hermes_home() == tmp_path / 'local' / 'hermes'
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'h' / 'profiles' / 'coder'))
    assert sources.hermes_home() == tmp_path / 'h'  # a profile home maps back to its root
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'h'))
    assert sources.hermes_home() == tmp_path / 'h'
    monkeypatch.setenv('TOKENSCOPE_HOME', str(tmp_path / 'x'))
    assert sources.hermes_home() == tmp_path / 'x'
    assert sources.hermes_home(tmp_path / 'arg') == tmp_path / 'arg'


def test_exclude_marker_leaves_profile_out(tmp_path):
    for name in ('keep', 'skip'):
        (tmp_path / 'profiles' / name / 'tokenscope').mkdir(parents=True)
    (tmp_path / 'profiles' / 'skip' / 'tokenscope' / sources.EXCLUDE_MARKER).touch()
    assert [n for n, _ in sources.profile_dirs(tmp_path)] == ['default', 'keep']
    assert [n for n, _ in sources.profile_dirs(tmp_path, only={'keep', 'skip'})] == ['keep']


def test_alert_switch(tmp_path, capsys):
    home = tmp_path / 'hermes'
    assert cli.main(['alert', '--home', str(home)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['enabled'] is True and out['auto_file'] is False and not (home / 'tokenscope').exists()
    assert cli.main(['alert', 'off', '--home', str(home)]) == 0
    capsys.readouterr()
    assert alert.settings(home / 'tokenscope')['enabled'] is False
    assert cli.main(['alert', 'on', '--auto-file', 'on', '--home', str(home)]) == 0
    capsys.readouterr()
    cfg = alert.settings(home / 'tokenscope')
    assert cfg['enabled'] is True and cfg['auto_file'] is True
    saved = json.loads((home / 'tokenscope' / alert.SETTINGS).read_text(encoding='utf-8'))
    saved['soon'] = 90_000
    (home / 'tokenscope' / alert.SETTINGS).write_text(json.dumps(saved), encoding='utf-8')
    cli.main(['alert', 'on', '--home', str(home)])
    cfg = alert.settings(home / 'tokenscope')
    assert cfg['soon'] == 90_000 and cfg['auto_file'] is True  # other keys survive a switch
    cli.main(['alert', 'on', '--auto-file', 'off', '--home', str(home)])
    assert alert.settings(home / 'tokenscope')['auto_file'] is False


def test_alert_default_writes_no_file(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr(alert, 'last_main', lambda db, sid: (155_000, 0))
    monkeypatch.setattr(alert, '_cwd', lambda: str(tmp_path / 'work'))
    started = []
    monkeypatch.setattr(alert, '_background', lambda fn, *a: started.append(fn))
    hook = alert.make_hook(tmp_path / 'root', data, tmp_path / 'ledger', clock=lambda: 10)
    out = hook(session_id='s1', platform='cli')
    assert out and 'very expensive' in out['context'] and 'Auto facts' not in out['context'] and started == []


def test_alert_message_is_generic():
    text = alert.message('now', 150_000, '/w', True)
    assert 'skill' not in text and 'LATEST.md' in text and 'Ben' not in text


def test_plugin_api_does_not_put_plugin_root_on_sys_path(tmp_path):
    """Load plugin_api in a clean interpreter with a stub host: tokenscope resolves, the plugin root is not importable."""
    stub = tmp_path / 'stub'
    stub.mkdir()
    (stub / 'hermes_constants.py').write_text(f'from pathlib import Path\ndef get_hermes_home():\n    return Path({str(tmp_path)!r})\n')
    code = ('import importlib.util, sys\n'
            f'spec = importlib.util.spec_from_file_location("plugin_api", {str(ROOT / "dashboard" / "plugin_api.py")!r})\n'
            'm = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
            'import tokenscope.sources\n'
            f'assert {str(ROOT)!r} not in sys.path\n'
            'assert importlib.util.find_spec("benchmarks") is None and importlib.util.find_spec("scripts") is None\n'
            'print("ok", tokenscope.__file__)\n')
    if importlib.util.find_spec('fastapi') is None:
        import pytest
        pytest.skip('fastapi not installed')
    env = {'PYTHONPATH': str(stub)}
    import os
    for k in ('SYSTEMROOT', 'SystemRoot', 'PATH', 'TEMP', 'TMP'):
        if k in os.environ:
            env[k] = os.environ[k]
    run = subprocess.run([sys.executable, '-c', code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith('ok') and str(ROOT / 'tokenscope') in run.stdout


def test_plugin_api_prefers_its_own_package_over_other_copies(tmp_path):
    """A stale tokenscope already imported, plus a ./tokenscope folder in the cwd, must not shadow the plugin's copy."""
    import os
    import pytest
    if importlib.util.find_spec('fastapi') is None:
        pytest.skip('fastapi not installed')
    stub = tmp_path / 'stub'
    (stub / 'tokenscope').mkdir(parents=True)
    (stub / 'tokenscope' / '__init__.py').write_text('STALE = True\n')
    (stub / 'hermes_constants.py').write_text(f'from pathlib import Path\ndef get_hermes_home():\n    return Path({str(tmp_path)!r})\n')
    (tmp_path / 'tokenscope').mkdir()
    (tmp_path / 'tokenscope' / '__init__.py').write_text('CWD = True\n')
    code = ('import importlib.util, sys\n'
            'import tokenscope\n'
            'assert hasattr(tokenscope, "STALE") or hasattr(tokenscope, "CWD")\n'  # another copy loaded first
            f'spec = importlib.util.spec_from_file_location("plugin_api", {str(ROOT / "dashboard" / "plugin_api.py")!r})\n'
            'm = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
            'import tokenscope, tokenscope.sources\n'
            'assert not hasattr(tokenscope, "STALE") and not hasattr(tokenscope, "CWD")\n'
            'print("ok", tokenscope.sources.__file__)\n')
    env = {'PYTHONPATH': str(stub)}
    for k in ('SYSTEMROOT', 'SystemRoot', 'PATH', 'TEMP', 'TMP'):
        if k in os.environ:
            env[k] = os.environ[k]
    run = subprocess.run([sys.executable, '-c', code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert str(ROOT / 'tokenscope' / 'sources.py') in run.stdout


def test_empty_home_explains_itself(tmp_path, capsys):
    assert cli.main(['today', '--home', str(tmp_path)]) == 0
    err = capsys.readouterr().err
    assert 'no ledger' in err and str(tmp_path) in err


def test_plugin_registers_hermes_cli_command(capsys, monkeypatch):
    import argparse
    import importlib.util
    spec = importlib.util.spec_from_file_location('ts_plugin_entry', ROOT / '__init__.py',
                                                  submodule_search_locations=[str(ROOT)])
    entry = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, entry)  # Hermes registers the entry package; relative imports need it
    spec.loader.exec_module(entry)
    parser = argparse.ArgumentParser()
    entry._cli_setup(parser)
    ns = parser.parse_args(['alert', 'status', '--home', str(ROOT / 'no-such-home')])
    assert entry._cli_run(ns) == 0
    assert 'alert' in capsys.readouterr().out
    assert entry._cli_run(parser.parse_args([])) == 0  # no args prints help instead of failing


def test_alert_sizes_drive_meter_and_alert(tmp_path, capsys):
    home = tmp_path / 'hermes'
    assert cli.main(['alert', '--cap', '200000', '--soon', '150_000', '--now', '180000', '--home', str(home)]) == 0
    cfg = alert.settings(home / 'tokenscope')
    assert (cfg['cap'], cfg['soon'], cfg['now'], cfg['enabled']) == (200_000, 150_000, 180_000, True)
    from tokenscope import summary
    assert summary.limits(home) == dict(cap=200_000, soon=150_000, now=180_000)
    assert summary.ctx_status(160_000, summary.limits(home)) == 'handoff soon'
    assert '160K / 200K' in alert.message('soon', 160_000, 'x', cap=cfg['cap'])
    capsys.readouterr()
    assert cli.main(['alert', '--soon', '190000', '--home', str(home)]) == 2  # soon must stay below now
    assert alert.settings(home / 'tokenscope')['soon'] == 150_000
    assert summary.limits(tmp_path / 'empty') == dict(cap=summary.CAP, soon=summary.SOON, now=summary.NOW)
