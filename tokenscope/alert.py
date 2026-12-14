"""pre_llm_call context-cost alert for the interactive hub chat. Proxy, not billing. Fail-soft; sid8 only in state."""

import json
import os
import random
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .outcomes import _try_lock, _unlock
from .sources import sid8
from .summary import CAP, NOW, SOON

DEFAULTS = dict(enabled=True, auto_file=False, cap=CAP, soon=SOON, now=NOW, idle_s=3600, idle_min=60_000)
SETTINGS, STATE = 'alert-settings.json', 'alert-state.json'
SKIP_PLATFORMS = {'cron', 'batch'}
MAX_STATE = 200
LOCK_WAIT = 0.25  # seconds; the hook is on the request path, so give up quickly and write best-effort


def settings(data_dir):
    out = dict(DEFAULTS)
    try:
        raw = json.loads((Path(data_dir) / SETTINGS).read_text(encoding='utf-8'))
        for k, v in DEFAULTS.items():
            if type(raw.get(k)) is type(v) and (type(v) is bool or raw[k] > 0):
                out[k] = raw[k]
    except (OSError, ValueError, AttributeError):
        pass
    return out


def _load(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if type(data) is dict else {}
    except (OSError, ValueError):
        return {}


def _tmp_name(path):
    return path.with_name(f'{STATE}.{os.getpid()}.{random.getrandbits(32):08x}.tmp')


def _save(path, state):
    """Atomic write via unique tmp; a failed write/replace removes the tmp. Callers serialise with _state_lock."""
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_name(path)
        tmp.write_text(json.dumps(state, separators=(',', ':')), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


@contextmanager
def _state_lock(path):
    """Advisory cross-process lock around the state read-modify-write. Never raises; after LOCK_WAIT s or on any
    lock error it yields unlocked (best-effort, a concurrent update may be lost). The OS drops it if the holder dies."""
    fd = locked = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path) + '.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o600)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                _try_lock(fd)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
    except OSError:
        pass
    try:
        yield
    finally:
        if fd is not None:
            if locked:
                try:
                    _unlock(fd)
                except OSError:
                    pass
            os.close(fd)


def last_main(db_path, session_id):
    """(prompt tokens, completion ts) of this session's latest successful main call, read-only; None if absent."""
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            r = db.execute("SELECT input_tokens, coalesce(ended_at, started_at) FROM requests WHERE session_id = ? "
                           "AND kind = 'main' AND outcome = 'success' AND input_tokens IS NOT NULL "
                           'ORDER BY started_at DESC, rowid DESC LIMIT 1', (session_id,)).fetchone()
    except (OSError, sqlite3.Error):
        return None
    return r if r and r[1] is not None else None


def _cwd():
    try:
        from agent.runtime_cwd import resolve_agent_cwd
        return str(resolve_agent_cwd())
    except Exception:
        return os.environ.get('TERMINAL_CWD') or os.getcwd()


def is_hub(home, payload):
    """Interactive default-profile chat: not a profile dir, no parent session, not cron/batch."""
    return (Path(home).parent.name != 'profiles' and not payload.get('parent_session_id')
            and (payload.get('platform') or '') not in SKIP_PLATFORMS and bool(payload.get('session_id')))


def decide(cfg, state, tokens, gap_s):
    """-> (kind, new_state). kind in None/'idle'/'soon'/'now'. One warning per level until context shrinks."""
    st = {'level': 0, 'idle': 0, **{k: v for k, v in state.items() if k in ('level', 'idle')}}
    if tokens < cfg['soon'] * 0.8:  # compression/new context: fully re-arm
        st['level'] = 0
    elif tokens < cfg['soon']:  # fell out of 'now' territory: allow 'now' again, not a repeat 'soon'
        st['level'] = min(st['level'], 1)
    kind = None
    if tokens >= cfg['now'] and st['level'] < 2:
        kind, st['level'] = 'now', 2
    elif tokens >= cfg['soon'] and st['level'] < 1:
        kind, st['level'] = 'soon', 1
    elif gap_s > cfg['idle_s'] and tokens >= cfg['idle_min'] and not st['idle']:
        kind, st['idle'] = 'idle', 1
    if gap_s <= cfg['idle_s']:
        st['idle'] = 0
    return kind, st


def message(kind, tokens, cwd, auto=None, cap=CAP):
    k = f'{round(tokens / 1000)}K / {cap // 1000}K'
    head = {'idle': f'Chat resumed after >1h idle; cache rebuilt, whole context ({k}) repaid.',
            'soon': f'Context is {k}: getting expensive.', 'now': f'Context is {k}: very expensive.'}[kind]
    tail = (f' Tell the user briefly. Write a short handoff now (goal, done, decisions, open items, next step; paths, '
            f'no secrets) to {cwd}/.hermes-handoff/LATEST.md; suggest a fresh chat in this folder that starts by reading it.')
    return head + tail + (' Auto facts saved.' if auto else '')


def _background(fn, *args):
    """Run fn off the hot path: daemon thread, never joined, exceptions swallowed."""
    def run():
        try:
            fn(*args)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def make_hook(home, data_dir, db_path, clock=time.time):
    """Return the pre_llm_call callback. Never raises."""
    def pre_llm_call(**payload):
        try:
            if not is_hub(home, payload):
                return None
            cfg = settings(data_dir)
            if not cfg['enabled']:
                return None
            row = last_main(db_path, payload['session_id'])
            if row is None:
                return None
            tokens, ts = row
            path = Path(data_dir) / STATE
            key = sid8(payload['session_id'])
            with _state_lock(path):
                state = _load(path)
                kind, new = decide(cfg, state.get(key, {}), tokens, max(0, clock() - ts))
                state.pop(key, None)
                state[key] = new  # re-insert: newest last, so trimming drops the oldest chats
                if len(state) > MAX_STATE:
                    state = dict(list(state.items())[-MAX_STATE:])
                _save(path, state)
            if kind is None:
                return None
            cwd, auto = _cwd(), None
            if kind == 'now' and cfg['auto_file']:
                from .handoff import write_auto
                _background(write_auto, cwd)
                auto = True
            return {'context': message(kind, tokens, cwd, auto, cfg['cap'])}
        except Exception:
            return None
    return pre_llm_call
