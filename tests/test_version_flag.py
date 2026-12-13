import importlib.metadata as metadata

import pytest

from tokenscope import cli


def test_version_flag_prints_the_package_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(['--version'])

    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith('tokenscope ')
    assert len(out.split()) == 2


def test_version_falls_back_to_plugin_yaml(tmp_path, monkeypatch):
    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, 'version', missing)
    package = tmp_path / 'tokenscope'
    package.mkdir()
    (tmp_path / 'plugin.yaml').write_text('name: tokenscope\nversion: "9.9.9"\n', encoding='utf-8')
    monkeypatch.setattr(cli, '__file__', str(package / 'cli.py'))

    assert cli._version() == '9.9.9'
