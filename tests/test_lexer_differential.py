"""The lazy command lexer (`_lex_family`) against the eager shlex reference it replaced (v0.8.2): same family for
every command, including unclosed quotes, comments, Windows paths, heredoc-ish text and punctuation runs."""
import random
import shlex

import pytest

from tokenscope import sources


def reference(command, depth):  # v0.8.2's _lex_family, verbatim
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.escape = ''
    lex.wordchars += r':\$%@,+'
    try:
        return sources._family(list(lex), depth)
    except ValueError:
        return 'other'


PIECES = ['git', 'status', 'log', 'pytest', '-q', 'npm', 'test', 'run', 'uv', 'python', '-m', 'cd', 'sudo', 'env',
          'A=1', 'bash', '-c', 'ls', 'C:\\Users\\x', '/tmp/a b', '$HOME', '&&', '||', ';', '|', '>', '2>&1', '(', ')',
          '"', "'", '#', '\n', ' ', '  ', '<<EOF', 'EOF', '\\', 'echo', '"a b"', "'c d'", '`x`', '$(y)', '%P%', '@f', ',', '+']


@pytest.mark.parametrize('seed', range(8))
def test_lazy_lexer_matches_the_eager_shlex_reference(seed):
    rng = random.Random(seed)
    for _ in range(2500):
        cmd = ''.join(rng.choice(PIECES) + rng.choice(['', ' ', ' ', '\n']) for _ in range(rng.randint(0, 14)))
        for depth in (0, 1, 2):
            assert sources._lex_family(cmd, depth) == reference(cmd, depth), (cmd, depth)
