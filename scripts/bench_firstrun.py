"""First-run benchmark: what a brand-new user sees from `tokenscope init` and `tokenscope optimise`.

Builds a clearly synthetic user home (Claude Code transcripts, Codex sessions, an OpenCode database) under --out, then
runs the CLI exactly as a new user would, with HOME / USERPROFILE / XDG / LOCALAPPDATA pointing into that folder so the
real home is never read. Prints one JSON object: which agents `init` found, what the default `optimise` found, and
wall times. Deterministic apart from timings; no network, no model calls.

    python scripts/bench_firstrun.py --out <empty dir> [--cli "python -m tokenscope"]

The synthetic workload has known inefficiencies, so a correct first run should surface them:
  * Claude Code: four ~25K-token test logs from Bash (R01), one file read 12 times unchanged (R02).
  * Codex: three long sessions with a lot of cached input and no tool data (volume that must not hide the above).
  * OpenCode: one session.
"""

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

DAY = 86400


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(t))


def claude(root, t0):
    """One interactive Claude Code session with known waste."""
    sid = 'aaaaaaaa-0000-4000-8000-000000000001'
    d = root / '.claude' / 'projects' / 'C--synthetic-project'
    d.mkdir(parents=True)
    lines, ctx, t = [], 8_000, t0
    log = 'FAILED tests/test_x.py::test_case - AssertionError ' * 2_000  # ~100K chars, ~25K est. tokens
    src = 'def handler(x):\n    return x\n' * 400  # ~12K chars, ~3K est. tokens
    n = 0

    def call(content, grow):
        nonlocal ctx, t, n
        n += 1
        t += 20
        usage = {'input_tokens': 3, 'cache_read_input_tokens': ctx, 'cache_creation_input_tokens': grow,
                 'output_tokens': 400}
        ctx += grow
        lines.append({'type': 'assistant', 'sessionId': sid, 'timestamp': iso(t), 'requestId': f'req_{n}',
                      'message': {'id': f'msg_{n}', 'model': 'claude-sonnet-4-6', 'usage': usage,
                                  'content': content}})

    def result(uid, text):
        lines.append({'type': 'user', 'sessionId': sid, 'timestamp': iso(t + 5),
                      'message': {'content': [{'type': 'tool_result', 'tool_use_id': uid, 'content': text}]}})

    for i in range(12):  # the same file, unchanged, read again and again
        call([{'type': 'tool_use', 'id': f'read{i}', 'name': 'Read', 'input': {'file_path': '/synthetic/app.py'}}], 500)
        result(f'read{i}', src)
    for i in range(4):  # full test logs pasted into context
        call([{'type': 'tool_use', 'id': f'bash{i}', 'name': 'Bash', 'input': {'command': 'pytest -q'}}], 600)
        result(f'bash{i}', log)
        call([{'type': 'text', 'text': 'Looking at the failures.'}], 26_000)
    for _ in range(20):  # later turns that keep re-sending all of the above
        call([{'type': 'text', 'text': 'Continuing.'}], 300)
    f = d / f'{sid}.jsonl'
    f.write_text('\n'.join(json.dumps(x) for x in lines) + '\n', encoding='utf-8')
    os.utime(f, (t0, t0))
    return n


def codex(root, t0):
    """Three long Codex sessions: plenty of usage, no tool results."""
    n = 0
    for s in range(3):
        tid = f'thread-synthetic-{s}'
        d = root / '.codex' / 'sessions' / '2026' / '12' / '18'
        d.mkdir(parents=True, exist_ok=True)
        lines = [{'timestamp': iso(t0), 'type': 'session_meta', 'payload': {'id': tid, 'session_id': tid}},
                 {'timestamp': iso(t0), 'type': 'turn_context', 'payload': {'turn_id': 'u1', 'model': 'gpt-5.5-codex'}}]
        for i in range(80):
            n += 1
            inp = 20_000 + 2_500 * i
            u = {'input_tokens': inp, 'cached_input_tokens': inp - 1_500, 'output_tokens': 600, 'total_tokens': inp + 600}
            lines.append({'timestamp': iso(t0 + 3600 * s + 30 * i), 'type': 'token_usage_record',
                          'payload': {'thread_id': tid, 'session_id': tid, 'response_id': f'r{s}-{i}', 'usage': u}})
        f = d / f'rollout-{s}.jsonl'
        f.write_text('\n'.join(json.dumps(x) for x in lines) + '\n', encoding='utf-8')
        os.utime(f, (t0, t0))
    return n


OPENCODE_SCHEMA = """CREATE TABLE session_v2 (id text PRIMARY KEY, project_id text NOT NULL, slug text NOT NULL,
    directory text NOT NULL, version text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL);
CREATE TABLE session_message (id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL,
    seq integer NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
CREATE TABLE session_part (message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL,
    type text NOT NULL, call_id text, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);"""


def opencode(root, t0):
    path = root / '.local' / 'share' / 'opencode' / 'opencode.db'
    path.parent.mkdir(parents=True)
    rows = []
    for i in range(20):
        ms = int((t0 + 40 * i) * 1000)
        data = {'time': {'created': ms, 'firstToken': ms + 400, 'completed': ms + 3000},
                'model': {'providerID': 'anthropic', 'id': 'claude-sonnet-4-6'}, 'finish': 'stop',
                'tokens': {'input': 50, 'output': 300, 'reasoning': 0, 'cache': {'read': 10_000 + 900 * i, 'write': 900}}}
        rows.append((f'msg_{i:03}', 'ses_synthetic', 'assistant', i, ms, ms, json.dumps(data)))
    with sqlite3.connect(path) as db:
        db.executescript(OPENCODE_SCHEMA)
        db.execute("INSERT INTO session_v2 VALUES ('ses_synthetic', 'p', 's', '/synthetic', 'v', 1, 1)")
        db.executemany('INSERT INTO session_message VALUES (?,?,?,?,?,?,?)', rows)
    return len(rows)


def build(out):
    t0 = time.time() - DAY  # yesterday: inside every default window, long past the in-progress guard
    user = out / 'userhome'
    return user, {'claude-code': claude(user, t0), 'codex': codex(user, t0), 'opencode': opencode(user, t0)}


def env_for(user, out):
    env = dict(os.environ)
    for k in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'HERMES_HOME', 'OPENCODE_DATA_DIR', 'TOKENSCOPE_HOME', 'XDG_DATA_HOME'):
        env.pop(k, None)
    env.update(HOME=str(user), USERPROFILE=str(user), LOCALAPPDATA=str(out / 'localappdata'),
               PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    return env


def run(cli, args, env):
    t = time.perf_counter()
    p = subprocess.run([*cli, *args], env=env, capture_output=True, text=True, encoding='utf-8', check=False)
    return p, round(time.perf_counter() - t, 3)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--out', type=Path, required=True, help='empty directory for the synthetic home')
    ap.add_argument('--cli', help='how to start tokenscope, e.g. "tokenscope" (default: this Python, -m tokenscope)')
    a = ap.parse_args(argv)
    if a.out.exists() and any(a.out.iterdir()):
        ap.error(f'{a.out} is not empty')
    a.out = a.out.resolve()
    a.out.mkdir(parents=True, exist_ok=True)
    user, written = build(a.out)
    env, cli = env_for(user, a.out), shlex.split(a.cli) if a.cli else [sys.executable, '-m', 'tokenscope']
    home = str(a.out / 'hermes')  # an empty Hermes home: a user without Hermes
    init, t_init = run(cli, ['init', '--home', home, '--json'], env)
    init_text, _ = run(cli, ['init', '--home', home], env)
    opt, t_opt = run(cli, ['optimise', '--home', home, '--json'], env)
    try:
        agents = {e['agent']: e for e in json.loads(init.stdout)['agents']}
    except ValueError:
        agents = {}
    try:
        rec = json.loads(opt.stdout)
    except ValueError:
        rec = {}
    findings = rec.get('findings') or []
    actionable = [f for f in findings if f['status'] in ('verified', 'investigate', 'experiment')]
    print(json.dumps({
        'synthetic_calls_written': written,
        'init': {'exit': init.returncode, 'seconds': t_init,
                 'agents_found': sorted(k for k, e in agents.items() if e.get('found')),
                 'agents_missed': sorted(k for k, n in written.items() if not (agents.get(k) or {}).get('found')),
                 'first_finding_in_init_output': 'FIRST THING TO LOOK AT' in init_text.stdout.upper()},
        'optimise_default': {'exit': opt.returncode, 'seconds': t_opt, 'source': rec.get('source'),
                             'tool_results': (rec.get('coverage') or {}).get('tool_results'),
                             'sources_named': sorted(rec.get('capabilities') or {}),
                             'findings': [(f['rule'], f['status']) for f in findings],
                             'actionable_findings': len(actionable)},
        'commands_to_first_actionable_finding': (1 if 'FIRST THING TO LOOK AT' in init_text.stdout.upper()
                                                 else 2 if actionable else None),
    }, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
