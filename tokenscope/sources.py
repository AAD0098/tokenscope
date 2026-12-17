"""Read-only loaders over every Hermes profile (ledgers + state.db). Fail soft; never emits prompts or replies."""

import functools
import hashlib
import itertools
import json
import os
import re
import shlex
import sqlite3
from contextlib import closing
from pathlib import Path

from .core import reader
from .ttlcache import TTLCache

READ_TOOLS = frozenset({'read_file', 'Read'})  # whole-file reads (attrib, optimise): the only results whose path is read
EXCLUDE_MARKER = 'exclude'  # an empty <profile>/tokenscope/exclude file leaves that profile out of reports


def sid8(session_id):
    return hashlib.sha256(str(session_id).encode()).hexdigest()[:8]


def hermes_home(arg=None):
    if arg:
        return Path(arg)
    if os.environ.get('TOKENSCOPE_HOME'):
        return Path(os.environ['TOKENSCOPE_HOME'])
    if os.environ.get('HERMES_HOME'):  # inside a profile this is <root>/profiles/<name>: report from the root
        home = Path(os.environ['HERMES_HOME'])
        return home.parent.parent if home.parent.name == 'profiles' else home
    base = os.environ.get('LOCALAPPDATA')
    if base and (Path(base) / 'hermes').is_dir():  # Windows install location
        return Path(base) / 'hermes'
    return Path.home() / '.hermes'  # Linux, macOS, WSL


AGENTS_DIR = ('tokenscope', 'agents')  # <home>/tokenscope/agents/<agent>/ is shaped like a profile dir (docs/sdk.md)
AGENT_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
WINDOWS_RESERVED = frozenset({'con', 'prn', 'aux', 'nul', *(f'{d}{i}' for d in ('com', 'lpt') for i in range(1, 10))})


def valid_agent(name):
    """An SDK agent name: a Hermes-style profile id that is also a safe directory name on Windows."""
    return type(name) is str and AGENT_NAME.fullmatch(name) is not None and name not in WINDOWS_RESERVED


def agent_dir(home, agent):
    return Path(home).joinpath(*AGENTS_DIR, agent)


def profile_dirs(home, only=None, agents=True):
    """[(profile name, dir)]: 'default' is the home itself; others live in home/profiles/<name>. With `agents`,
    SDK agents follow as 'agent:<name>' (a colon cannot occur in a Hermes profile name). Hermes-specific callers
    (state.db, config, chat context) pass agents=False."""
    out = [('default', home)] + [(p.name, p) for p in sorted((home / 'profiles').glob('*')) if p.is_dir()]
    if agents:
        out += [(f'agent:{p.name}', p) for p in sorted(home.joinpath(*AGENTS_DIR).glob('*'))
                if p.is_dir() and valid_agent(p.name)]
    return [(n, d) for n, d in out if not (d / 'tokenscope' / EXCLUDE_MARKER).exists() and (not only or n in only)]


def _ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)


def _load_requests(home, only=None, since=None, columns=None):
    """Successful ledger rows from all profiles, each tagged with 'profile'. `columns` (a tuple of requests-table column
    names, must include started_at) keeps only those fields per row: a caller that reads a handful of fields
    avoids holding the other ~15 for every call. A column a ledger lacks raises ValueError (it is never read as an
    empty ledger). Default: every column."""
    if columns is not None:
        if (not isinstance(columns, (tuple, list)) or not columns or 'started_at' not in columns
                or not all(isinstance(c, str) and re.fullmatch(r'[a-z_]+', c) for c in columns)):
            raise ValueError('columns must be a non-empty tuple of plain column names including started_at')
    sel = ', '.join(columns) if columns else '*'
    rows = []
    for name, d in profile_dirs(home, only):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                if columns:
                    have = {r[1] for r in db.execute('PRAGMA table_info(requests)')}
                    have = {h.lower() for h in have}
                    if have and not set(columns) <= have:  # no table at all: the query below fails and the ledger is skipped
                        raise ValueError(f"ledger of profile {name} lacks column(s): {', '.join(sorted(set(columns) - have))}")
                q = f"SELECT {sel} FROM requests WHERE outcome = 'success' AND typeof(started_at) IN ('integer', 'real')" + (
                    ' AND started_at >= ?' if since is not None else '')
                rows += [dict(r, profile=name) for r in db.execute(q, (since,) if since is not None else ())]
        except (OSError, sqlite3.Error):
            continue
    rows.sort(key=lambda r: r['started_at'] or 0)
    return rows


def load_latency_rows(home, only=None, since=None):
    """Main-call ledger rows (success and failed) since `since`, each tagged with 'profile', 'timed' (a
    `request_timing` row exists), 'first_chunk_at' and 'finish_reason'. A ledger without the 0.6 timing table gives
    timed=False on every row: timing not recorded, never 0."""
    rows = []
    for name, d in profile_dirs(home, only):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                where = " WHERE r.kind = 'main' AND typeof(r.started_at) IN ('integer', 'real')" + (
                    ' AND r.started_at >= ?' if since is not None else '')
                timed = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'request_timing'").fetchone()
                q = ('SELECT r.*, t.event_id IS NOT NULL AS timed, t.first_chunk_at, t.finish_reason FROM requests r '
                     'LEFT JOIN request_timing t ON t.event_id = r.event_id' if timed else
                     'SELECT r.*, 0 AS timed, NULL AS first_chunk_at, NULL AS finish_reason FROM requests r') + where
                rows += [dict(r, profile=name) for r in db.execute(q, (since,) if since is not None else ())]
        except (OSError, sqlite3.Error):
            continue
    rows.sort(key=lambda r: r['started_at'] or 0)
    return rows


def ledger_start(home, only=None):
    """Epoch of the earliest ledger row (any outcome) across the profiles, or None when there is no readable ledger.
    Days before it are not covered by the ledger: report them as unknown, never as zero."""
    starts = []
    for _name, d in profile_dirs(home, only):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                v = db.execute('SELECT MIN(started_at) FROM requests').fetchone()[0]
                if v is not None:
                    starts.append(v)
        except (OSError, sqlite3.Error):
            continue
    return min(starts, default=None)


def latest_main_by_profile(home, only=None):
    """[row]: the most recent successful main-call row of each profile (SQL ORDER BY/LIMIT), tagged with 'profile'."""
    out = []
    for name, d in profile_dirs(home, only, agents=False):
        try:
            with reader(d / 'tokenscope' / 'ledger.sqlite3') as db:
                if db is None:
                    continue
                r = db.execute("SELECT * FROM requests WHERE outcome = 'success' AND kind = 'main' AND session_id IS NOT NULL "
                               'AND started_at IS NOT NULL ORDER BY started_at DESC LIMIT 1').fetchone()
        except (OSError, sqlite3.Error):
            continue
        if r:
            out.append(dict(r, profile=name))
    return out


def latest_main(home, only=None):
    """Most recent successful main-call row across profiles (or only those named), or None."""
    return max(latest_main_by_profile(home, only), key=lambda r: r['started_at'], default=None)


def _each_state(home, only=None):
    for name, d in profile_dirs(home, only, agents=False):
        p = d / 'state.db'
        if p.exists():
            try:
                with closing(_ro(p)) as db:
                    yield name, db
            except (OSError, sqlite3.Error):
                continue


def load_sessions(home, only=None):
    """session_id -> dict(model, cwd, root, parent) merged over state.db files. Default: all profiles, unfiltered
    (delegation trees cross profiles). With `only` (profile names), just those profiles' state.db files are opened:
    the dashboard uses it so one profile's page never shows another's model or project metadata."""
    meta = {}
    for _, db in _each_state(home, only):
        try:
            for sid, model, cwd, root, parent in db.execute(
                    'SELECT id, model, cwd, git_repo_root, parent_session_id FROM sessions'):
                meta.setdefault(sid, dict(model=model, cwd=cwd, root=root, parent=parent))
        except sqlite3.Error:
            continue
    return meta


_ENV = re.compile(r'[A-Za-z_]\w*=\S*$')
_PUNCT = set('();<>|&')
_LOOPS = {'for', 'while', 'until', 'case', 'select', '[', '[['}  # head names a list/condition, not a command: skip to the next separator
_KEYWORDS = {'if', 'then', 'else', 'elif', 'do', 'done', 'fi', 'esac', 'in', '!', '{', '}', 'function'}
_WRAPPERS = {'sudo', 'env', 'nohup', 'command', 'exec', 'time', 'nice'}
_WRAP_VALUE = {'sudo': {'-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U', '-r', '-t'}, 'env': {'-u', '-C', '-S'}, 'nice': {'-n'}, 'time': {'-f', '-o'}}  # flags that take a separate value
_SHELLS = {'bash', 'sh', 'zsh', 'dash'}
_POWERSHELL = {'powershell', 'pwsh'}
# Only these names are ever reported; any other first word (including a pasted secret) is 'other'.
FAMILIES = frozenset("""
    cce git gh python python3 py pip pip3 uv pytest ruff mypy node npm npx pnpm yarn bun deno tsc cargo rustc go make cmake
    cat ls dir type head tail wc sort uniq tee echo printf pwd mkdir rm cp mv touch chmod rg grep find sed awk jq diff
    curl wget ssh scp rsync tar unzip docker kubectl hermes tokenscope playwright sqlite3 code sleep test xargs which where
    ps kill tasklist taskkill get-content get-childitem select-string set-content powershell pwsh bash sh zsh cmd winget
""".split()) | {'shell loop'}


_CMD_RUN = re.compile(r'/[ck]$', re.I)  # cmd switches: stop scanning at anything else (a separator, a word, a secret)
_CMD_SWITCH = re.compile(r'/(?:[qdsaux]|[ev](?::\w+)?|t:\w+|f:\w+)$', re.I)


def _base(tok):
    name = tok.replace('\\', '/').rsplit('/', 1)[-1].lower()
    return name[:-4] if name.endswith('.exe') else name


def _is_sep(tok):
    return all(c in _PUNCT for c in tok)


class _Toks:
    """A command's tokens, lexed on demand. `_family` decides from the first few tokens of a command that is often
    hundreds of tokens long (scripts, heredocs), so lexing all of it was most of a tool-result scan."""
    __slots__ = ('_it', '_buf', '_done')

    def __init__(self, tokens):
        self._it, self._buf, self._done = iter(tokens), [], False

    def has(self, i):
        buf = self._buf
        while len(buf) <= i and not self._done:
            t = next(self._it, None)  # a posix shlex yields '' for an empty quoted word and stops at None
            if t is None:
                self._done = True
            else:
                buf.append(t)
        return i < len(buf)

    def __getitem__(self, i):
        if not self.has(i):
            raise IndexError(i)
        return self._buf[i]

    def after(self, i):
        return itertools.takewhile(self.has, itertools.count(i + 1))


def _family(toks, depth, i=0):
    if not isinstance(toks, _Toks):
        toks = _Toks(toks)
    kw = False
    while toks.has(i):
        t = toks[i]
        name = _base(t)
        if _is_sep(t) or _ENV.match(t):
            i += 1
        elif name in ('cd', 'pushd', 'popd') or name in _LOOPS:
            kw = kw or name in _LOOPS
            while toks.has(i) and not _is_sep(toks[i]):
                i += 1
        elif name in _KEYWORDS:
            kw, i = True, i + 1
        elif name in _WRAPPERS:
            i += 1
            while toks.has(i) and (toks[i].startswith('-') or _ENV.match(toks[i])):
                i += 2 if toks[i] in _WRAP_VALUE.get(name, ()) else 1
        elif name == 'cmd' and depth < 2:
            run = next((j for j in toks.after(i) if _CMD_RUN.match(toks[j]) or not _CMD_SWITCH.match(toks[j])), None)
            if run is None or not _CMD_RUN.match(toks[run]):  # no /c or /k before a separator or a non-switch: plain cmd
                return 'cmd'
            if not toks.has(run + 1):
                return 'cmd'
            return command_family(toks[run + 1], depth + 1) if not toks.has(run + 2) else _family(toks, depth + 1, run + 1)
        elif name in _SHELLS | _POWERSHELL and depth < 2:
            flag = ('-command', '-c') if name in _POWERSHELL else None
            run = next((j for j in toks.after(i) if toks[j].lower() in flag) if flag else
                       (j for j in toks.after(i) if toks[j][:1] == '-' and toks[j][1:2] != '-' and 'c' in toks[j]), None)
            if run is not None and toks.has(run + 1):
                return command_family(toks[run + 1], depth + 1)
            return name if name in FAMILIES else 'other'
        else:
            return name if name in FAMILIES else 'other'
    return 'shell loop' if kw else 'other'


def command_family(command, depth=0):
    """Family of a shell command from a fixed allow-list (FAMILIES); every other first word is 'other', so a secret
    pasted as a command can never become a label. Skips separators (&& || ; |), `cd X`, VAR=val, shell keywords and
    sudo/env/nohup wrappers, unwraps `bash -c '...'` / `powershell -Command '...'`; a loop with no command is
    'shell loop'. Only the family is ever returned or stored; the raw text of up to 2,048 recent commands (each at most
    4,000 characters) sits in an in-process LRU for the life of the process, so do not call this from a long-running
    server without `_family_of.cache_clear()`."""
    if not isinstance(command, str):
        return 'other'
    return _family_of(command, depth) if len(command) <= _MEMO_MAX_LEN else _lex_family(command, depth)


_MEMO_MAX_LEN = 4000  # longer commands are rare and one-off; caching them would only pin memory
_PLAIN_ID = re.compile(r'[A-Za-z0-9_.:-]{1,200}')  # tool-call ids as providers issue them (call_..., toolu_...)


def _sqlite_order(v):
    """Sort key matching SQLite's ORDER BY across storage classes: NULL < numbers < text < blobs."""
    if v is None:
        return (0,)
    if isinstance(v, (int, float)):
        return (1, v)
    if isinstance(v, str):
        return (2, v.encode('utf-8', 'surrogatepass'))  # BINARY collation compares UTF-8 bytes
    return (3, bytes(v))


# With escape='' the lexer below can fail in one way only: input ending inside a quote ("No closing quotation").
# Outside quotes '#' always comments out the rest of its line (shlex checks commenters before every other class, in
# every unquoted state) and a quote always opens a quoted run that ends at the same quote character. So this scan
# predicts the error exactly, and the tokens can then be produced lazily instead of all up front.
_QUOTING = re.compile(r"""#[^\n]*|'[^']*'|"[^"]*"|(['"])""")


def _unclosed_quote(command):
    return any(m.group(1) for m in _QUOTING.finditer(command))


def _lex_family(command, depth):
    if _unclosed_quote(command):  # shlex would raise ValueError somewhere in the command: never a family
        return 'other'
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.escape = ''  # keep Windows backslashes
    lex.wordchars += r':\$%@,+'  # drive letters, paths, $VARs
    try:
        return _family(_Toks(lex), depth)
    except ValueError:  # not expected after the check above; kept so a lexer surprise is 'other', never a crash
        return 'other'


# the same command text recurs (agents re-run `git status`, `pytest`...); a result is a pure function of (text, depth)
_family_of = functools.lru_cache(maxsize=2048)(_lex_family)


_PATHISH = re.compile(r'\b[\w-]{1,60}\.[A-Za-z]{1,6}\b')   # file-name-like tokens (basenames only)
_IDISH = re.compile(r'\b(?=[\w-]{0,80}\d)[\w-]{10,80}\b')  # id-like: long, has a digit (bounded: no backtracking blowup)


def distinctive(text, cap=5000):
    """Up to `cap` lower-cased file names / id-like tokens in text (used in-process only, never output)."""
    # Neither pattern can match across a newline, so scanning each distinct line once finds exactly the same tokens;
    # repeated lines (logs, listings, retried output) are then scanned once instead of every time.
    lines = set(text[:400_000].split('\n'))
    found = {t.lower() for rx in (_PATHISH, _IDISH) for line in lines for t in rx.findall(line) if len(t) >= 6}
    return sorted(found, key=lambda t: (-len(t), t))[:cap]  # ties by name: the same tokens survive the cap every run


_WORD = re.compile(r'[\w-]+(?:\.[\w-]+)*')


def _words(text):
    return set(_WORD.findall(text))


def _unreferenced(content, later_words):
    """True/False/None. None = no distinctive identifiers, so no judgement (conservative). Whole-token match:
    'a.py' does not match 'data.py'."""
    ids = distinctive(content or '')
    if len(ids) < 3:
        return None
    return not any(i in later_words for i in ids)


def _session_ts_index(db):
    """True when messages has a full (not partial) index led by (session_id, timestamp): Hermes creates
    idx_messages_session on it. Read from the schema, never created: a Hermes database is never modified."""
    for name, partial in db.execute("SELECT name, partial FROM pragma_index_list('messages')"):
        if not partial and [r[0] for r in db.execute(
                'SELECT name FROM pragma_index_info(?) ORDER BY seqno', (name,))][:2] == ['session_id', 'timestamp']:
            return True
    return False


# Distinct session ids in index order by skip-scan (one index seek per session, not a pass over every message), each
# kept when it has a message at or after ?1. The NULL session (legacy rows) is checked separately and comes first,
# as it does in `ORDER BY session_id`.
_SESSIONS_SINCE = """
WITH RECURSIVE s(id) AS (
    SELECT (SELECT min(session_id) FROM messages)
    UNION ALL
    SELECT (SELECT min(session_id) FROM messages WHERE session_id > s.id) FROM s WHERE s.id IS NOT NULL)
SELECT id FROM s WHERE id IS NOT NULL AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id AND m.timestamp >= ?1)
"""


def _sessions_since(db, since):
    """Session ids with at least one message at or after `since`, in `ORDER BY session_id` order. Cost: one index
    seek per session in the database plus one per session kept (needs `_session_ts_index`)."""
    null = db.execute('SELECT 1 FROM messages WHERE session_id IS NULL AND timestamp >= ? LIMIT 1', (since,)).fetchone()
    return ([None] if null else []) + [r[0] for r in db.execute(_SESSIONS_SINCE, (since,))]


def _load_tool_results(home, only=None, since=None, big_tokens=20_000):
    """One dict per tool result: session, tool, chars, ts, later_calls (assistant turns after it, stopping at a
    detected compression summary), bounded (such a boundary exists), path (read_file basename), unreferenced
    (heuristic, results >= big_tokens only: no later assistant text/tool args shares a distinctive identifier).
    Content is measured/compared in-process, never returned."""
    out = []
    for _, db in _each_state(home, only):
        try:
            cols = {r[1] for r in db.execute('PRAGMA table_info(messages)')}
            flag = '_compressed_summary' if '_compressed_summary' in cols else '0'
            act = 'active = 1' if 'active' in cols else '1 = 1'  # older schemas have no active column
            # length() reads a row's overflow pages: only results need it (assistant/boundary sizes are unused)
            pick = (f"role, tool_name, tool_call_id, CASE WHEN role = 'tool' THEN length(content) END, timestamp, id, {flag} "
                    f"FROM messages WHERE {act} AND (role IN ('tool','assistant') OR {flag} = 1)")
            # Scoped (Hermes's idx_messages_session present, a window given): only sessions with a message inside the
            # window are read, and only their rows inside it. A result outside the window is never reported and every
            # row a reported result needs (the assistant turns and compression boundaries AFTER it) is at or after its
            # own timestamp, so the rows before `since` cannot change any output: v0.8 read and sorted all of history
            # here, which made every page load cost O(state.db size) whatever the date range (199 s at 1M calls).
            # since > 0: a NULL timestamp counts as 0 below, so it is inside a window only when since <= 0, and SQL's
            # `timestamp >= ?` would drop it. For since > 0 NULL rows sort first in a session and are never "after".
            scoped = since is not None and since > 0 and _session_ts_index(db)
            seq = {}
            if scoped:
                one = f'SELECT {pick} AND session_id IS ? AND timestamp >= ? ORDER BY timestamp, id'
                for sid in _sessions_since(db, since):
                    items = [('boundary' if summ else role, name, cid, n or 0, ts, mid)
                             for role, name, cid, n, ts, mid, summ in db.execute(one, (sid, since))]
                    if items:
                        seq[sid] = items
            else:
                for sid, role, name, cid, n, ts, mid, summ in db.execute(
                        f'SELECT session_id, {pick} ORDER BY session_id, timestamp, id'):
                    seq.setdefault(sid, []).append(('boundary' if summ else role, name, cid, n or 0, ts, mid))
            big = {sid for sid, items in seq.items() if any(r == 'tool' and n // 4 >= big_tokens for r, _, _, n, *_ in items)}
            # Only sessions with a result inside the window produce rows, so only their assistant rows are fetched
            # (v0.8.1 fetched every assistant row in history: ~1 s per state.db whatever the window).
            live = set(seq) if since is None else {
                sid for sid, items in seq.items() if any(r == 'tool' and name and (ts or 0) >= since for r, name, _, _, ts, _ in items)}
            # Without Hermes's session index (older state.db): ONE ordered walk over the assistant rows, since a query
            # per session would rescan the whole table each time. With it, `scoped` queries each live session instead. The sorter only carries (session_id, id, active); each row's text is then
            # fetched by primary key, and `content` only for sessions that have a big result, so no message text sits in
            # SQLite's sort buffer or temp files and only ONE session's word sets are held in memory.
            args, fams = {}, {}  # (session, tool_call id) -> path (read_file) / command family (terminal)
            # Same, by call id alone: fallback when a result's call sits in another session. Values are
            # (session, row id, value): the LAST definition in (session_id, id) order wins, whichever pass found it.
            args_any, fams_any = {}, {}
            fix = []  # (row, tool_call_id): path/family are filled once every session was read
            built = {}  # session -> its result rows; emitted in session order after all DB work succeeded

            def build(sid, items, atext):
                # One backward pass per session (was a slice + scan per tool result, quadratic): assistant turns after
                # each result up to the next compression boundary, and the 'unreferenced' words accumulated newest first.
                rows, later_n, cut, later, seen = [], 0, False, set(), False
                for k in range(len(items) - 1, -1, -1):
                    role, name, cid, n, ts, mid = items[k]
                    if role == 'boundary':
                        later_n, cut = 0, True
                    elif role == 'assistant':
                        later_n += 1
                        later |= atext.get(mid, set())
                        seen = True
                    elif role == 'tool' and name and not (since is not None and (ts or 0) < since):
                        row = dict(session=sid, tool=name, chars=n, ts=ts, later_calls=later_n, bounded=cut, path=None)
                        if name == 'terminal':
                            row['family'] = 'other'
                        fix.append((row, cid))
                        if n // 4 >= big_tokens:
                            content = db.execute('SELECT content FROM messages WHERE id=?', (mid,)).fetchone()[0]
                            row['unreferenced'] = _unreferenced(content, later) if seen else None
                        rows.append(row)
                rows.reverse()
                built[sid] = rows

            def last(m, key, at, value):  # keep the definition v0.8.1's `ORDER BY session_id, id` walk saw last
                if key not in m or m[key][0] <= at:
                    m[key] = (at, value)

            def calls(sid, mid, tc, live_session=True):
                at = (_sqlite_order(sid), _sqlite_order(mid))
                try:
                    for call in json.loads(tc):
                        fn = call.get('function') or {}
                        keys = list(filter(None, (call.get('id'), call.get('call_id'))))
                        if fn.get('name') == 'terminal':
                            a = fn.get('arguments')
                            a = json.loads(a or '{}') if isinstance(a, str) else a
                            fam = (a or {}).get('command') if isinstance(a, dict) else None  # classified lazily below
                            for key in keys:
                                if live_session:
                                    fams[sid, key] = fam
                                last(fams_any, key, at, fam)
                        if fn.get('name') == 'read_file':
                            path = (json.loads(fn.get('arguments') or '{}') or {}).get('path')
                            if isinstance(path, str):
                                for key in keys:
                                    if live_session:
                                        args[sid, key] = path.replace('\\', '/')
                                    last(args_any, key, at, path.replace('\\', '/'))
                except (ValueError, TypeError, AttributeError):
                    return

            def assistant_groups():
                """(session, [(id, active, in window, content or None, tool_calls)]) for every live session, in
                session order. `content` is read only for sessions with a big result and, when scoped, only for rows
                inside the window (the only ones that can follow a reported result)."""
                if scoped:
                    for sid in seq:
                        if sid in live:
                            text = 'CASE WHEN timestamp >= ?2 THEN content END' if sid in big else 'NULL'
                            yield sid, db.execute(  # a session_id index: no other session read (ORDER BY id is a sort
                                # of this session's rows unless idx_messages_session_id(session_id, id) also exists)
                                f"SELECT id, {act}, timestamp >= ?2, {text}, tool_calls FROM messages "
                                "WHERE session_id IS ?1 AND role = 'assistant' ORDER BY id", (sid, since)).fetchall()
                    return
                fetch_all = 'SELECT content, tool_calls FROM messages WHERE id=?'
                fetch_calls = 'SELECT NULL, tool_calls FROM messages WHERE id=?'
                for sid, group in itertools.groupby(
                        db.execute(f"SELECT session_id, id, {act} FROM messages WHERE role='assistant' ORDER BY session_id, id"),
                        key=lambda r: r[0]):
                    if sid in live:
                        yield sid, ((mid, active, True, *db.execute(fetch_all if sid in big else fetch_calls, (mid,)).fetchone())
                                    for _, mid, active in group)

            for sid, group in assistant_groups():
                atext = {}
                for mid, active, inwin, c, tc in group:
                    if sid in big and active and inwin:  # an inactive row's text never counts as "later"; its calls still resolve results
                        atext[mid] = _words(((c or '') + ' ' + (tc or '')).replace('\\\\', '/').replace('\\', '/').lower())
                    if tc is not None:
                        calls(sid, mid, tc)
                if sid in seq:
                    build(sid, seq[sid], atext)
            for sid in live:  # live sessions with no assistant row (tool-only): nothing to look up
                if sid not in built:
                    build(sid, seq[sid], {})
            # A result whose own session does not define its call resolves by call id across ALL sessions. The sessions
            # the window skipped are read once (tool_calls only, streamed, unsorted) and only for such call ids.
            # Only fields a report reads count: `path` of read-tool results (attrib, optimise) and `family` of terminal
            # results. Other rows keep v0.8.1's own-session-then-any lookup over whatever this scan saw.
            orphans = {cid for row, cid in fix if cid and (
                (row['tool'] in READ_TOOLS and (row['session'], cid) not in args)
                or ('family' in row and (row['session'], cid) not in fams))}
            if orphans:
                # Plain ids (the provider alphabet) appear verbatim in the JSON text, so a regex skips the json.loads of
                # rows that cannot match. Any other id (escaped, non-str) disables the shortcut: every row is parsed.
                plain = len(orphans) <= 512 and all(isinstance(o, str) and _PLAIN_ID.fullmatch(o) for o in orphans)
                needle = re.compile('|'.join(map(re.escape, sorted(orphans)))).search if plain else None
                for sid, mid, tc in db.execute("SELECT session_id, id, tool_calls FROM messages "
                                               "WHERE role='assistant' AND tool_calls IS NOT NULL"):
                    if sid in live or (needle is not None and isinstance(tc, str) and not needle(tc)):
                        continue
                    calls(sid, mid, tc, live_session=False)
            # Only commands a reported result points at are classified (shlex was ~70% of this scan when every terminal
            # call in history was); the memo lives for this scan only, so no command text outlives it.
            memo = {}

            def family(cmd):
                if cmd not in memo:
                    memo[cmd] = command_family(cmd) if not isinstance(cmd, str) or len(cmd) > _MEMO_MAX_LEN else _lex_family(cmd, 0)
                return memo[cmd]
            for row, cid in fix:
                key = row['session'], cid
                row['path'] = args[key] if key in args else (args_any[cid][1] if cid in args_any else None)
                if 'family' in row:
                    row['family'] = family(fams[key]) if key in fams else (family(fams_any[cid][1]) if cid in fams_any else 'other')
            for sid in seq:
                out.extend(built.get(sid, ()))
        except sqlite3.Error:
            continue
    return out


# ---- short-lived scan cache (opt-in) -------------------------------------------------------------------------
# The dashboard fires several routes at once and each used to re-read the same ledgers and state.db (about 3 s per
# tool-result scan, and the scans fight for the GIL, so seven routes took 26 s instead of 4). With SCAN_TTL > 0 an
# identical scan within the TTL is shared, and a second caller waits for the first instead of repeating it.
# A CLI process runs once, so the default (0) caches nothing. Callers get copies, never the cached rows.
# Bounded twice: at most SCAN_MAX_ENTRIES scans and SCAN_MAX_CELLS row x column cells in total (about 68 bytes per
# cell measured on CPython 3.14, so ~136 MB at worst); a scan bigger than the whole budget is used once, never kept.
# The dashboard drops every scan 5 s after its last route finishes (scan_cache_clear), so an idle page holds none.
SCAN_TTL = 0
SCAN_MAX_ENTRIES = 8
SCAN_MAX_CELLS = 2_000_000
_scans = TTLCache(ttl=0, max_entries=SCAN_MAX_ENTRIES, max_weight=SCAN_MAX_CELLS,
                  weigh=lambda rows: sum(len(r) for r in rows), name='scans')


def scan_cache_clear():
    """Drop every shared scan (running scans finish normally)."""
    _scans.clear()


def scan_cache_stats():
    """Counters only (no keys, no rows); ``weight`` is in row x column cells."""
    return _scans.stats()


def _memo(kind, home, only, since, extra, load, ts_key):
    """Rows of ``load(home, only, floor)`` shared for SCAN_TTL seconds. ``floor`` is ``since`` rounded down to the
    minute so concurrent callers (whose ``since`` differ by milliseconds) share one scan; each caller then gets
    exactly its own window by filtering on ``ts_key``."""
    if SCAN_TTL <= 0 or since is None:
        return load(home, only, since)
    floor = since - since % 60
    key = (kind, str(Path(home)), tuple(only) if only is not None else None, floor, extra)
    _scans.ttl = SCAN_TTL
    rows = _scans.get_or_compute(key, lambda: load(home, only, floor))
    return [dict(r) for r in rows if (r.get(ts_key) or 0) >= since]


def load_requests(home, only=None, since=None, columns=None):
    """See ``_load_requests``; shared across concurrent callers when SCAN_TTL > 0."""
    if columns is not None and not (isinstance(columns, (tuple, list)) and columns):
        return _load_requests(home, only, since, columns)  # malformed: let the loader reject it, uncached
    return _memo('requests', home, only, since, tuple(columns) if columns else None,
                 lambda h, o, f: _load_requests(h, o, f, columns), 'started_at')


def load_tool_results(home, only=None, since=None, big_tokens=20_000):
    """See ``_load_tool_results``; shared across concurrent callers when SCAN_TTL > 0."""
    return _memo('results', home, only, since, big_tokens, lambda h, o, f: _load_tool_results(h, o, f, big_tokens), 'ts')


def load_config(home):
    """Optional read-only <home>/tokenscope/limits.json: {"routes": {route: {"5h": n, "week": n}},
    "multipliers": {model-substring: x}}. Missing/invalid => {} (limits stay 'unknown', never guessed)."""
    try:
        cfg = json.loads((Path(home) / 'tokenscope' / 'limits.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    # wrongly typed entries are dropped, so their limit stays 'unknown'
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    mult, routes = cfg.get('multipliers'), cfg.get('routes')
    return {'multipliers': {k: v for k, v in mult.items() if num(v)} if isinstance(mult, dict) else {},
            'routes': ({r: {k: v for k, v in lim.items() if num(v)} for r, lim in routes.items() if isinstance(lim, dict)}
                       if isinstance(routes, dict) else {})}
