"""Allowlisted, read-only view of a Hermes profile's config.yaml for configuration-aware recommendations.

Only the keys in ALLOWLIST are ever extracted; every other line (credentials, tokens, providers, paths, unrelated
sections) is discarded as it is scanned and never stored, returned or logged. Environment files are never opened.
The file is read in a bounded way (MAX_BYTES). The parser is a minimal YAML subset (block mappings, scalars): a
dependency-free reader for a handful of scalar keys, not a general YAML loader. Anything it cannot read with certainty
is reported as unreadable/invalid, never guessed.

Keys exist here only if they are documented in, and present in DEFAULT_CONFIG of, the Hermes release in VERIFIED_VERSION.
Nothing is ever changed: advice carries commands for the user to run, and a rollback for each.
"""

import json
import re
from pathlib import Path

VERIFIED_VERSION = '1.0.4'  # Hermes release the allowlist below was checked against (hermes_cli/config_defaults.py)
MAX_BYTES = 256 * 1024
_CFG_DOC = 'apps/docs/content/en/user-guide/configuration.mdx'
_DEFAULTS = 'hermes_cli/config_defaults.py'
_PROFILE = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
_NAME = re.compile(r'[A-Za-z0-9._:/@+-]{1,80}')
_KEY = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*)|\s*)$')
_INT, _FLOAT = re.compile(r'[+-]?\d+'), re.compile(r'[+-]?(\d+\.\d*|\.\d+)')
_VERSION = re.compile(r'\d+\.\d+\.\d+')
BAD = object()  # sentinel: present but not a readable scalar

# key -> (type, Hermes default, what it does per the Hermes docs, evidence: files under the Hermes install)
ALLOWLIST = {
    'compression.threshold': ('ratio', 0.5, 'compress when context usage exceeds this ratio of the model window',
                              (_DEFAULTS, _CFG_DOC)),
    'compression.threshold_tokens': ('tokens', None, 'absolute token cap for the compression trigger; the lower of it and the ratio applies',
                                     (_DEFAULTS, _CFG_DOC)),
    'compression.proactive_prune_tokens': ('tokens', 0, 'opt-in deterministic prune of old tool results; each commit breaks the prompt-cache prefix (0 = off)',
                                           (_DEFAULTS, _CFG_DOC)),
    'compression.micro_compact': ('bool', False, 'opt-in rolling summary after each turn; every pass breaks the prompt-cache prefix',
                                  (_DEFAULTS, 'apps/docs/content/en/developer-guide/micro-compaction.md')),
    'delegation.max_spawn_depth': ('count', 1, 'subagent nesting depth (1 = flat); each level multiplies cost per the Hermes comment',
                                   (_DEFAULTS,)),
    'model.default': ('name', '', 'the profile\'s main model (legacy form: top-level `model: <name>`)',
                      (_DEFAULTS, 'apps/docs/content/en/integrations/providers.md', 'hermes_cli/config.py')),
}
_PARENTS = {k.rsplit('.', 1)[0] for k in ALLOWLIST} | {k.split('.')[0] for k in ALLOWLIST}


def _scalar(raw):
    """Parse one inline value of a mapping line. BAD for anything that is not a plain readable scalar."""
    v = raw.strip()
    if not v or v[0] in '|>&*![{%@`':
        return BAD
    if v[0] in '"\'':
        end = v.find(v[0], 1)
        rest = v[end + 1:].strip() if end > 0 else 'x'
        return v[1:end] if end > 0 and (not rest or rest.startswith('#')) else BAD
    v = re.split(r'\s+#', v, maxsplit=1)[0].strip()
    if v.lower() in ('null', '~'):
        return None
    if v in ('true', 'false'):
        return v == 'true'
    if _INT.fullmatch(v):
        return int(v)
    return float(v) if _FLOAT.fullmatch(v) else v


def _valid(kind, v):
    if kind == 'tokens':
        return v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)
    if kind == 'count':
        return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 100
    if kind == 'ratio':
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 1
    if kind == 'bool':
        return isinstance(v, bool)
    return isinstance(v, str) and (v == '' or bool(_NAME.fullmatch(v)))  # 'name'


def parse(text):
    """(status, {allowlisted key: value}, {key: 'invalid'}) from config.yaml text. Everything else is discarded."""
    values, invalid, seen, stack, pending, skip = {}, {}, set(), [], None, None
    malformed = False
    saw_key = False

    def settle(path, v, closing=False):
        nonlocal malformed
        if path == 'model':
            path = 'model.default'
        if path not in ALLOWLIST:
            return
        if path in seen:
            malformed = True  # ambiguous duplicate: never pick one
        seen.add(path)
        if v is BAD or not _valid(ALLOWLIST[path][0], v):
            invalid[path] = 'invalid'
        else:
            values[path] = v

    for line in text.splitlines():
        body = line.lstrip(' ')
        if not body.strip() or body.lstrip().startswith('#'):
            continue
        if line[:len(line) - len(body)].count('\t') or body.startswith('\t'):
            return 'malformed', {}, {}
        indent = len(line) - len(body)
        if skip is not None and indent > skip:
            continue  # inside a block scalar: not a mapping
        skip = None
        if pending is not None:
            if indent <= pending[0]:
                settle(pending[1], None)  # `key:` with nothing nested = null
            pending = None
        if body.startswith('-'):
            continue
        m = _KEY.match(body.rstrip())
        if not m:
            continue
        saw_key = True
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = '.'.join([k for _, k in stack] + [m.group(1)])
        if m.group(2) is None or not m.group(2).strip() or m.group(2).lstrip().startswith('#'):
            stack.append((indent, m.group(1)))
            if path in ALLOWLIST or path == 'model':
                pending = (indent, path)
            continue
        if m.group(2).strip()[0] in '|>':
            skip = indent
        if path in ALLOWLIST or path == 'model':
            settle(path, _scalar(m.group(2)))
    if pending is not None:
        settle(pending[1], None)
    if malformed or (text.strip() and not saw_key):
        return 'malformed', {}, {}
    return 'ok', values, invalid


def _read(path):
    try:
        with open(path, 'rb') as f:
            data = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return 'no_file', ''
    except OSError:
        return 'unreadable', ''
    if len(data) > MAX_BYTES or b'\x00' in data:
        return 'unreadable', ''
    try:
        return 'ok', data.decode('utf-8')
    except UnicodeDecodeError:
        return 'unreadable', ''


class Reader:
    """One per Snapshot: reads each profile's config once, caches only allowlisted values."""

    def __init__(self, home=None):
        self.home, self._p, self._v = (Path(home) if home else None), {}, False
        self._version = None

    def version(self):
        if not self._v:
            self._v = True
            if self.home:
                st, text = _read(self.home / 'hermes-agent' / 'install-stamp.json')
                try:
                    v = json.loads(text).get('baseVersion') if st == 'ok' else None
                except (ValueError, AttributeError):
                    v = None
                self._version = v if isinstance(v, str) and _VERSION.fullmatch(v) else None
        return self._version

    def version_status(self):
        v = self.version()
        return 'unknown' if v is None else 'verified' if v == VERIFIED_VERSION else 'unverified'

    def profile(self, name):
        """(status, values, invalid). status: ok | no_file | unreadable | malformed | not_hermes."""
        if name not in self._p:
            if not self.home or not isinstance(name, str) or not (name == 'default' or _PROFILE.fullmatch(name)):
                self._p[name] = ('not_hermes', {}, {})
            else:
                path = self.home / 'config.yaml' if name == 'default' else self.home / 'profiles' / name / 'config.yaml'
                st, text = _read(path)
                self._p[name] = (parse(text) if st == 'ok' else (st, {}, {}))
                del text
        return self._p[name]

    def observe(self, name, key):
        """{profile, state, value}: state set | default | invalid | unknown (file missing/unreadable/malformed)."""
        st, values, invalid = self.profile(name)
        if st != 'ok':
            return dict(profile=name, state='unknown', reason=st, value=None)
        if key in invalid:
            return dict(profile=name, state='invalid', value=None)
        if key in values:
            return dict(profile=name, state='set', value=values[key])
        return dict(profile=name, state='default', value=ALLOWLIST[key][1])


def _fmt(v):
    return 'null' if v is None else str(v).lower() if isinstance(v, bool) else str(v)


def _p(name):
    return '' if name == 'default' else f'-p {name} '


def _rollback(o, key):
    if o['state'] == 'default':
        return f"hermes {_p(o['profile'])}config unset {key}   (the key was not set; Hermes falls back to its default)"
    if o['value'] is None:
        return f"edit config.yaml (`hermes {_p(o['profile'])}config path`) and restore `{key}: null`"
    return f"hermes {_p(o['profile'])}config set {key} {_fmt(o['value'])}"


def advise(reader, profiles, key, change, consequences=(), verify=''):
    """The configuration block of one finding for one allowlisted key, or None if no affected profile is a Hermes
    profile (claude-code/SDK agents have no Hermes config). Precise only when the installed Hermes version is the
    verified one AND every affected profile's value was safely read; otherwise a conditional investigation."""
    assert key in ALLOWLIST, key  # never reference a key outside the verified allowlist
    kind, default, effect, docs = ALLOWLIST[key]
    obs = [reader.observe(p, key) for p in sorted(set(profiles))]
    obs = [o for o in obs if o.get('reason') != 'not_hermes']
    if not obs:
        return None
    precise = reader.version_status() == 'verified' and all(o['state'] in ('set', 'default') for o in obs)
    out = dict(key=key, effect=effect, hermes_version=reader.version(), verified_against=VERIFIED_VERSION,
               version_status=reader.version_status(), documented_in=list(docs), mode='precise' if precise else 'conditional',
               observed=[dict(profile=o['profile'], state=o['state'], **({'value': o['value']} if o['state'] != 'unknown' and o['state'] != 'invalid' else {}),
                              **({'reason': o['reason']} if o.get('reason') else {})) for o in obs],
               applies_to_profiles=[o['profile'] for o in obs], automatic=False)
    if precise:
        out.update(intervention=change, consequences=list(consequences), verification=verify,
                   rollback=[_rollback(o, key) for o in obs],
                   note='Nothing was changed. Record the observed value first; each profile has its own config.yaml.')
    else:
        vs = reader.version_status()
        why = ('the setting could not be read safely for every affected profile' if vs == 'verified' else
               'the installed Hermes version could not be determined' if vs == 'unknown' else
               f'this installed Hermes ({reader.version()}) differs from the version the key was verified against ({VERIFIED_VERSION})')
        out.update(intervention=f'Check whether your Hermes version exposes `{key}` and what it is set to (`hermes {_p(obs[0]["profile"])}config get {key}`): {why}. '
                                'No change is proposed until that is confirmed.',
                   consequences=[], verification=verify or f'hermes {_p(obs[0]["profile"])}config get {key}',
                   rollback=[], note='Conditional: no precise instruction is given and nothing was changed, so there is nothing to roll back.')
    return out
