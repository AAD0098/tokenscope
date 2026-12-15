"""Configuration-aware advice (tokenscope/hermesconfig.py): allowlist, privacy, per-profile values, version gating.

EXPECTED (written before the first run; every fixture uses the 14-session R04 `context_rewrite` shape, profile `coder`):
 A  coder config sets compression.proactive_prune_tokens=48000, micro_compact=false, threshold=0.5, plus api keys/tokens
    in sections the allowlist must not touch; stamp says Hermes 1.0.4.
    -> one R04 context_rewrite finding with configuration entries for proactive_prune_tokens (observed 48000, precise,
       rollback `hermes -p coder config set compression.proactive_prune_tokens 48000`) and threshold (observed 0.5);
       NO micro_compact entry (already false: not the lever). No secret string anywhere in JSON, text or reader state.
 B  the default profile sets prune=48000, coder's file sets nothing -> coder's finding has no prune entry (override is per profile);
    its threshold entry is state `default` with rollback `config unset`.
 C  version 1.0.5 -> every entry conditional, text says the version differs, no rollback command, no precise value proposed.
    no stamp -> conditional, 'could not be determined'.
 D  no config.yaml / malformed (tab indent, duplicate allowlisted key) / oversize -> conditional entries, nothing echoed.
 E  profile `agent:claude-code` -> no configuration (not a Hermes profile).
 F  R03 (15 uncached calls, peak 130,014) -> threshold_tokens entry (unset = lever); a cap already below the peak -> no entry.
 G  R06 with max_spawn_depth 3 -> entry proposing 1; depth 1 (flat) -> no entry.
 H  R05 abstention (no outcomes) -> no configuration.
 I  an unknown/credential key is refused by advise() and by the parser; only config.yaml and install-stamp.json are opened.
"""

import json
import re

import pytest
from test_optimise import SCHEMA, T0, doc_of, errors, long_session, op, row, snap, strings_of, wording_violations

from tokenscope import hermesconfig as hc

LEAKS = ('sk-LEAK-main', 'tok-LEAK-auth', 'sk-LEAK-prov', 'sk-LEAK-deleg', 'LEAK-base-url')
SECRETS = f"""
providers:
  anthropic:
    api_key: {LEAKS[2]}
auth:
  token: {LEAKS[1]}
delegation:
  api_key: {LEAKS[3]}
  base_url: https://{LEAKS[4]}.example/v1
  max_spawn_depth: 3
model:
  default: claude-x
  api_key: {LEAKS[0]}
  base_url: https://{LEAKS[4]}.example/v1
"""
CODER = f"""# profile config
compression:
  enabled: true
  threshold: 0.5   # ratio
  micro_compact: false
  proactive_prune_tokens: 48000
  api_key: {LEAKS[0]}
{SECRETS}"""


def home(tmp_path, coder=CODER, default=None, version='1.0.4'):
    tmp_path.mkdir(parents=True, exist_ok=True)
    if coder is not None:
        (tmp_path / 'profiles' / 'coder').mkdir(parents=True, exist_ok=True)
        (tmp_path / 'profiles' / 'coder' / 'config.yaml').write_text(coder, encoding='utf-8')
    if default is not None:
        (tmp_path / 'config.yaml').write_text(default, encoding='utf-8')
    if version:
        (tmp_path / 'hermes-agent').mkdir(exist_ok=True)
        (tmp_path / 'hermes-agent' / 'install-stamp.json').write_text(json.dumps(dict(baseVersion=version, commit='x')), encoding='utf-8')
    return tmp_path


def rewrite_rows(profile='coder'):
    rows = []
    for i in range(14):  # a 150K call, then 135K with only the 20K prefix still cached: context_rewrite
        rows.append(row(f's{i}', 0, T0 + i * 100, 150_000, read=149_000, write=1_000, profile=profile))
        rows.append(row(f's{i}', 1, T0 + i * 100 + 20, 135_000, read=20_000, write=115_000, profile=profile))
    return rows


def cfg_of(tmp_path, rows=None, **kw):
    s = snap(rows=rows or rewrite_rows(), hcfg=hc.Reader(tmp_path), **kw)
    (f,) = op.r04_cache_rebuilds(s)
    return f, {c['key']: c for c in f.get('configuration', [])}, s


def test_a_precise_entries_with_observed_value_rollback_and_no_leak(tmp_path):
    f, c, s = cfg_of(home(tmp_path))
    assert f['scope']['association'] == 'context_rewrite' and set(c) == {'compression.proactive_prune_tokens', 'compression.threshold'}
    e = c['compression.proactive_prune_tokens']
    assert e['mode'] == 'precise' and e['observed'] == [dict(profile='coder', state='set', value=48000)]
    assert e['rollback'] == ['hermes -p coder config set compression.proactive_prune_tokens 48000']
    assert e['applies_to_profiles'] == ['coder']
    assert e['hermes_version'] == '1.0.4' == e['verified_against'] and e['automatic'] is False and e['consequences']
    d = doc_of(s)
    blob = json.dumps(d) + op.render(d, show_all=True) + '\n'.join('\n'.join(op.render_finding(x, full=True)) for x in d['findings'])
    blob += repr(vars(s.hcfg)) + repr(hc.parse(CODER))
    assert not [x for x in LEAKS if x in blob]
    assert d['groups'][0]['configuration'] == f['configuration'] and errors(d, SCHEMA) == []
    texts = list(strings_of(d)) + op.render(d, show_all=True).splitlines() + [x for g in d['groups'] for x in op.render_group(g, d, full=True)]
    assert wording_violations(texts) == []  # configuration wording obeys the same subscription guard


def test_b_override_is_per_profile(tmp_path):
    f, c, _ = cfg_of(home(tmp_path, coder='compression:\n  micro_compact: false\n', default='compression:\n  proactive_prune_tokens: 48000\n'))
    assert 'compression.proactive_prune_tokens' not in c  # the default profile's value is not coder's
    t = c['compression.threshold']
    assert t['observed'] == [dict(profile='coder', state='default', value=0.5)] and t['rollback'][0].startswith('hermes -p coder config unset compression.threshold')
    mixed = home(tmp_path / 'm', coder='compression:\n  proactive_prune_tokens: 0\n', default='compression:\n  proactive_prune_tokens: 48000\n')
    rows = rewrite_rows('coder') + rewrite_rows('default')
    _, cm, _ = cfg_of(mixed, rows=[dict(r, session_id='d' + r['session_id']) if r['profile'] == 'default' else r for r in rows])
    assert cm['compression.proactive_prune_tokens']['applies_to_profiles'] == ['default']  # only where the value is the lever
    f2, c2, _ = cfg_of(home(tmp_path / 'x', coder=None, default='compression:\n  proactive_prune_tokens: 48000\n'), rows=rewrite_rows('default'))
    assert c2['compression.proactive_prune_tokens']['rollback'] == ['hermes config set compression.proactive_prune_tokens 48000']  # no -p for default


@pytest.mark.parametrize('version,why', [('1.0.5', 'differs'), (None, 'could not be determined')])
def test_c_version_mismatch_or_unknown_is_conditional(tmp_path, version, why):
    f, c, _ = cfg_of(home(tmp_path, version=version))
    assert c
    for e in c.values():
        assert e['mode'] == 'conditional' and e['intervention'].startswith('Check whether your Hermes version exposes') and why in e['intervention']
        assert e['rollback'] == [] and 'Trial' not in e['intervention'] and '48000' not in e['intervention']


@pytest.mark.parametrize('text', [None, 'compression:\n\tthreshold: 0.5\n', 'compression:\n  threshold: 0.5\n  threshold: 0.6\n',
                                  'compression:\n  threshold: [0.5\n', '#' * (hc.MAX_BYTES + 10), 'just text\n'])
def test_d_missing_malformed_or_oversize_is_conditional_and_silent(tmp_path, text):
    f, c, s = cfg_of(home(tmp_path, coder=text))
    assert c and all(e['mode'] == 'conditional' for e in c.values())
    assert ('unknown' in json.dumps(c) or 'invalid' in json.dumps(c)) and 'Trial' not in json.dumps(c)


def test_e_non_hermes_profile_has_no_configuration(tmp_path):
    s = snap(rows=rewrite_rows('agent:claude-code'), hcfg=hc.Reader(home(tmp_path)))
    (f,) = op.r04_cache_rebuilds(s)
    assert 'configuration' not in f


def test_f_r03_threshold_tokens_only_when_it_is_the_lever(tmp_path):
    rows = [row('a', i, T0 + 30 * i, 130_000 + i, profile='coder') for i in range(15)]
    (f,) = op.r03_context_growth(snap(rows=rows, hcfg=hc.Reader(home(tmp_path))))
    (e,) = f['configuration']
    assert e['key'] == 'compression.threshold_tokens' and e['observed'][0]['state'] == 'default' and '130,014' in e['intervention']
    capped = home(tmp_path / 'c', coder='compression:\n  threshold_tokens: 100000\n')
    (f,) = op.r03_context_growth(snap(rows=rows, hcfg=hc.Reader(capped)))
    assert 'configuration' not in f


@pytest.mark.parametrize('depth,expect', [(3, True), (1, False)])
def test_g_r06_depth_entry_only_above_flat(tmp_path, depth, expect):
    meta = {f'k{i}': dict(model='m', cwd=None, root=None, parent='hub') for i in range(6)}
    rows = long_session('hub', n=3) + [r for i in range(6) for r in long_session(f'k{i}', n=3)]
    (f,) = op.r06_delegation(snap(rows=rows, meta=meta, hcfg=hc.Reader(home(tmp_path, coder=f'delegation:\n  max_spawn_depth: {depth}\n'))))
    assert bool(f.get('configuration')) is expect
    if expect:
        assert f['configuration'][0]['rollback'] == ['hermes -p coder config set delegation.max_spawn_depth 3']


def test_h_abstaining_r05_carries_no_configuration(tmp_path):
    (f,) = op.r05_model_allocation(snap(rows=long_session('a'), hcfg=hc.Reader(home(tmp_path))))
    assert f['status'] == 'collect_evidence' and 'configuration' not in f


def test_i_unknown_keys_refused_and_only_two_files_opened(tmp_path, monkeypatch):
    for k in ('compression.api_key', 'model.api_key', 'delegation.api_key', 'providers', 'auth.token', 'model.base_url'):
        assert k not in hc.ALLOWLIST
        with pytest.raises(AssertionError):
            hc.advise(hc.Reader(home(tmp_path)), ['coder'], k, 'x')
    status, values, invalid = hc.parse(CODER)
    assert status == 'ok' and set(values) <= set(hc.ALLOWLIST) and values['model.default'] == 'claude-x' and invalid == {}
    (tmp_path / '.env').write_text('ANTHROPIC_API_KEY=sk-LEAK-env\n')
    opened = []
    real = open
    monkeypatch.setattr(hc, 'open', lambda p, *a, **k: (opened.append(str(p).replace('\\', '/')), real(p, *a, **k))[1], raising=False)
    cfg_of(tmp_path)
    assert opened and all(p.endswith(('config.yaml', 'install-stamp.json')) for p in opened), opened


def test_parser_edges():
    assert hc.parse('model: some-model\n')[1] == {'model.default': 'some-model'}  # legacy scalar form
    assert hc.parse('compression:\n  threshold_tokens:\n  proactive_prune_tokens: "0"\n')[2] == {'compression.proactive_prune_tokens': 'invalid'}
    assert hc.parse('compression:\n  threshold_tokens:\n')[1] == {'compression.threshold_tokens': None}
    assert hc.parse('x: |\n  compression:\n    threshold: 0.9\n')[1] == {}  # inside a block scalar
    assert hc.parse('compression:\n  threshold: 7\n')[2] == {'compression.threshold': 'invalid'}
    assert hc.parse('') == ('ok', {}, {})
    assert re.fullmatch(r'\d+\.\d+\.\d+', hc.VERIFIED_VERSION)


def test_h2_r05_simulated_experiment_names_model_default_with_rollback(tmp_path, monkeypatch):
    from test_optimise import tasks_for

    from tokenscope import counterfactual
    rows, sids = [], []
    for i in range(40):
        for model, sid in (('opus', f'o{i}'), ('haiku', f'h{i}')):
            rows.append(row(sid, 0, T0 + i * 100 + (model == 'haiku'), 50_000, model=model, profile='coder'))
            sids.append(sid)
    monkeypatch.setattr(counterfactual, 'compare', lambda *a, **k: dict(targets=[dict(
        target='haiku', verdict='cheaper per verified success (bounded)', per_success=dict(point=1.0), target_tasks=40)]))
    cfg = home(tmp_path, coder='model:\n  default: opus\n')
    s = snap(rows=rows, tasks=tasks_for(sids, [True] * 80), mult={'opus': 5.0}, hcfg=hc.Reader(cfg))
    (f,) = op.r05_model_allocation(s)
    (e,) = f['configuration']
    assert f['status'] == 'experiment' and e['key'] == 'model.default' and e['observed'][0]['value'] == 'opus'
    assert e['rollback'] == ['hermes -p coder config set model.default opus'] and 'haiku' in e['intervention'] and 'do not change routing' in e['intervention']
