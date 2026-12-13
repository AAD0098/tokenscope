import importlib.util
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('render_terminal_svg', Path(__file__).resolve().parents[1] / 'scripts' / 'render_terminal_svg.py')
r = importlib.util.module_from_spec(SPEC)
sys.modules['render_terminal_svg'] = r
SPEC.loader.exec_module(r)

PY = Path(sys.executable).as_posix()


def step(code):
    """A --step that runs a one-line Python program (forward slashes only: the renderer does not parse backslashes)."""
    return f'{PY} -c "{code}"'


def test_hostile_output_is_escaped_and_valid_xml():
    code = "print('<script>alert(1)</script>&' + chr(34) + chr(39) + 'x');print('a' + chr(27) + '[31mred' + chr(27) + '[0m' + chr(0) + chr(7) + 'z')"
    svg = r.render([step(code)], [])
    ET.fromstring(svg)  # well-formed: ANSI and control characters are gone
    assert '<script' not in svg and '\x1b' not in svg and '\x00' not in svg
    assert '&lt;script&gt;' in svg and 'aredz' in svg


def test_nonzero_exit_writes_nothing_unless_allowed():
    bad = step('import sys;print(1);sys.exit(1)')
    with pytest.raises(r.RenderError, match='exited 1'):
        r.render([bad], [])
    assert '<svg' in r.render([bad], [], allowed={0, 1})


def test_home_path_in_output_is_refused():
    leak = step(f"print('{Path.home().as_posix()}/project')")  # the real home, as a path could appear in output
    assert 'HOME' in r.sandbox_env('b', 80)  # inside the sandbox, ~ is the sandbox itself
    with pytest.raises(r.RenderError, match='private-looking'):
        r.render([leak], [])
    with pytest.raises(r.RenderError, match='private-looking'):  # a caller-supplied marker (e.g. a project name)
        r.render([step("print('Acme-Secret-Project')")], [], extra_markers=('acme-secret-project',))
    svg = r.render([step("import os;print(os.getcwd())")], [])  # the sandbox folder is shown as ./
    assert 'tsrender-' not in svg and ('>./<' in svg or '>.\<' in svg)


def test_step_runs_in_a_sandboxed_home():
    svg = r.render([step("import os;print(os.environ['HOME']==os.environ['USERPROFILE']==os.environ['HERMES_HOME'])")], [])
    # printing the sandbox path would be refused; the equality of all three variables is what the step reports
    assert 'True' in svg
    for var in ('HERMES_HOME', 'CLAUDE_CONFIG_DIR', 'LOCALAPPDATA'):
        assert var in r.sandbox_env('x', 80)


def test_display_must_match_steps_and_max_lines_is_validated():
    with pytest.raises(r.RenderError, match='--display'):
        r.render([step("print(1)"), step("print(2)")], ['only one'])
    with pytest.raises(r.RenderError):
        r.render([step("print(1)")], [], max_lines=-1)


def test_cut_marks_long_output_and_long_lines():
    svg = r.render([step("print('\\n'.join('l%d' % i for i in range(60)));print('w'*300)")], [], rows=10, max_lines=50)
    assert 'more lines)' in svg  # max_lines above rows-1 is capped, and the cut is marked
    assert '…' in r.build([('c', ['w' * 300])], 40, 5, 't', 1, 1)


def test_real_command_recorded_in_desc_even_with_display():
    svg = r.render([step("print(1)")], ['tokenscope profile'])
    assert '<desc>Real output of:' in svg and 'tokenscope profile' in svg


def test_tokenscope_step_runs_against_checkout_in_sandbox():
    svg = r.render(['tokenscope --version'], [])
    ET.fromstring(svg)
    assert 'tokenscope' in svg.lower() and os.path.expanduser('~') not in svg
