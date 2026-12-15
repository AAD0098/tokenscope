"""Context capacity per model from authoritative sources only; never guessed.

explicit: <home>/tokenscope/limits.json {"context_windows": {exact-model-name: tokens}} (user config, wins).
recorded: <home>/context_length_cache.yaml, Hermes' own probe cache ("model@base_url: tokens"). Only that one
          field of that one file is read (no credentials). A model recorded with conflicting values is unknown.
Matching is exact on the model string: no prefix, substring or family inference. Anything else is 'unknown'."""

import json
import re
from pathlib import Path

EXPLICIT, RECORDED, UNKNOWN = 'explicit', 'recorded', 'unknown'
_LINE = re.compile(r'^\s+(.+?)@https?://\S*:\s*(\d+)\s*$')


def _tokens(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 and v == int(v) else None


def load(home):
    home, explicit, recorded = Path(home), {}, {}
    try:
        cw = json.loads((home / 'tokenscope' / 'limits.json').read_text(encoding='utf-8')).get('context_windows')
        explicit = {str(k): n for k, v in cw.items() if (n := _tokens(v))} if isinstance(cw, dict) else {}
    except (OSError, ValueError, AttributeError):
        pass
    try:
        seen = {}
        for line in (home / 'context_length_cache.yaml').read_text(encoding='utf-8').splitlines():
            m = _LINE.match(line)
            if m and (n := _tokens(int(m.group(2)))):
                seen.setdefault(m.group(1).strip().strip('"\''), set()).add(n)
        recorded = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}
    except (OSError, ValueError):
        pass
    return dict(explicit=explicit, recorded=recorded)


def resolve(caps, model):
    """(tokens or None, 'explicit'|'recorded'|'unknown') for this exact model string."""
    for label in (EXPLICIT, RECORDED):
        n = (caps.get(label) or {}).get(model)
        if n:
            return n, label
    return None, UNKNOWN
