import importlib.metadata as metadata
from pathlib import Path

import pytest

from tokenscope import cli


def test_version_flag_prints_the_package_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(['--version'])

    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith('tokenscope ')
    assert len(out.split()) == 2


def _no_distributions(monkeypatch):
    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, 'distribution', missing)


def test_version_falls_back_to_plugin_yaml(tmp_path, monkeypatch):
    _no_distributions(monkeypatch)
    package = tmp_path / 'tokenscope'
    package.mkdir()
    (tmp_path / 'plugin.yaml').write_text('name: tokenscope\nversion: "9.9.9"\n', encoding='utf-8')
    monkeypatch.setattr(cli, '__file__', str(package / 'cli.py'))

    assert cli._version() == '9.9.9'


class _Dist:
    def __init__(self, root, version, files=('tokenscope/__init__.py', 'tokenscope/cli.py')):
        self.root, self.version, self.files = Path(root), version, list(files)

    def locate_file(self, path):
        return self.root / path


def _package(tmp_path, monkeypatch, dists):
    site = tmp_path / 'site-packages'
    (site / 'tokenscope').mkdir(parents=True)
    monkeypatch.setattr(cli, '__file__', str(site / 'tokenscope' / 'cli.py'))

    def distribution(name):
        if name in dists:
            return dists[name](site)
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, 'distribution', distribution)


def test_version_comes_from_the_tokenscope_ai_distribution(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch, {'tokenscope-ai': lambda site: _Dist(site, '1.2.3')})
    assert cli.installed_version() == '1.2.3'


def test_a_pre_rename_git_install_still_reports_its_version(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch, {'tokenscope': lambda site: _Dist(site, '0.8.0')})
    assert cli.installed_version() == '0.8.0'


def test_an_unrelated_tokenscope_distribution_is_never_reported(tmp_path, monkeypatch):
    """`tokenscope` on PyPI is another project. If it is installed elsewhere, its version must not leak into ours."""
    _package(tmp_path, monkeypatch, {'tokenscope': lambda site: _Dist(tmp_path / 'elsewhere', '0.2.0')})
    (tmp_path / 'site-packages' / 'plugin.yaml').write_text('version: "4.5.6"\n', encoding='utf-8')
    assert cli.installed_version() is None
    assert cli._version() == '4.5.6'


def test_a_distribution_that_does_not_record_the_package_is_ignored(tmp_path, monkeypatch):
    """Same site-packages, but its RECORD does not list tokenscope/__init__.py (e.g. a different top-level package)."""
    _package(tmp_path, monkeypatch, {'tokenscope': lambda site: _Dist(site, '0.2.0', files=['token_scope/__init__.py'])})
    assert cli.installed_version() is None


def test_an_editable_install_falls_back_to_plugin_yaml(tmp_path, monkeypatch):
    """PEP 660 editable installs record no package files; the version then comes from plugin.yaml in the checkout."""
    _package(tmp_path, monkeypatch, {'tokenscope-ai': lambda site: _Dist(site, '0.0.0', files=['__editable__.pth'])})
    (tmp_path / 'site-packages' / 'plugin.yaml').write_text('version: "7.7.7"\n', encoding='utf-8')
    assert cli._version() == '7.7.7'


def test_export_uses_the_same_version_lookup(tmp_path, monkeypatch):
    from tokenscope import export
    _package(tmp_path, monkeypatch, {'tokenscope-ai': lambda site: _Dist(site, '3.2.1')})
    assert export._version() == '3.2.1'
