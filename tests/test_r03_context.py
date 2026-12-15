"""R03 model-aware context fixtures. Expected outcome per fixture is declared in CASES before anything runs:
(name, rows factory args, caps, expected triggers on the one finding; None = abstain)."""

import json

import pytest

from tokenscope import modelcaps
from tokenscope import optimise as op
from test_optimise import NOW, SCHEMA, T0, errors, row, snap

K = 1000


def sess(sid='s', n=12, inp=lambda i: 130 * K, read=lambda i, p: 0, model=lambda i: 'm', write=0, gap=30):
    """n main calls; `read(i, input)` cache-read tokens; one call every `gap` seconds."""
    return [row(sid, i, T0 + gap * i, inp(i), read=read(i, inp(i)), write=write, model=model(i)) for i in range(n)]


stable = lambda i, p: p - 1000  # prefix read back from cache
caps = lambda **kw: dict(explicit=kw, recorded={})

CASES = [
    # large stable heavily cached context: must not fire, capacity known or not
    ('large_stable_cached_1M', dict(inp=lambda i: 300 * K + i, read=stable), caps(m=1_000_000), None),
    ('large_stable_cached_128K_pressure', dict(inp=lambda i: 110 * K + i, read=stable), caps(m=128_000), None),
    ('large_stable_cached_unknown', dict(inp=lambda i: 300 * K + i, read=stable), caps(), None),
    # small (< old 120K threshold) but doubling, prefix rewritten every call (read ~10%)
    ('small_fast_growing_rewritten', dict(inp=lambda i: 10 * K + 6 * K * i, read=lambda i, p: p // 10), caps(m=200_000), ['growth_rewrites']),
    # flat, uncached, small: rewriting without growth or pressure is not R03
    ('small_flat_rewritten', dict(inp=lambda i: 20 * K), caps(m=200_000), None),
    # large + uncached on a small window
    ('frequent_rewrites_high_pressure', dict(inp=lambda i: 105 * K + i), caps(m=128_000), ['pressure_uncached']),
    # unknown capacity: labelled fallback on the configured threshold, only if uncached
    ('unknown_uncached_over_threshold', dict(inp=lambda i: 130 * K), caps(), ['configured_threshold_only']),
    # same 130K uncached session, differing capacities
    ('cap_128K', dict(inp=lambda i: 130 * K), caps(m=128_000), ['pressure_uncached']),
    ('cap_200K', dict(inp=lambda i: 130 * K), caps(m=200_000), ['pressure_uncached']),  # 0.65
    ('cap_400K', dict(inp=lambda i: 130 * K), caps(m=400_000), None),                   # 0.325
    ('cap_1M', dict(inp=lambda i: 130 * K), caps(m=1_000_000), None),                   # 0.13
    # capacity change: 12 calls on a 1M model, then 12 on a 128K model: only the second half is under pressure
    ('capacity_change_into_small', dict(n=24, model=lambda i: 'big' if i < 12 else 'small'), caps(big=1_000_000, small=128_000), ['pressure_uncached']),
    # only 6 calls after the switch: < 10 pressured calls
    ('capacity_change_too_few', dict(n=18, model=lambda i: 'big' if i < 12 else 'small'), caps(big=1_000_000, small=128_000), None),
    # model switching every call breaks the cache each time; that is not a rewrite and not pressure on 1M
    ('model_switching', dict(n=20, inp=lambda i: 300 * K, model=lambda i: 'a' if i % 2 else 'b'), caps(a=1_000_000, b=1_000_000), None),
]


@pytest.mark.parametrize('name,kw,cp,expect', CASES, ids=[c[0] for c in CASES])
def test_r03_fixture(name, kw, cp, expect):
    found = op.r03_context_growth(snap(rows=sess(**kw), caps=cp))
    if expect is None:
        assert found == []
        return
    (f,) = found
    (top,) = f['observation']['top_sessions']
    assert top['triggers'] == expect
    assert f['evidence_level'] == ('inferred' if expect == ['configured_threshold_only'] else 'observed')
    assert 'compact' not in f['recommendation']['action'].lower()
    assert f['observation']['calls_over_threshold'] == top['calls_over_threshold']


def test_capacity_source_label_and_pressure():
    (f,) = op.r03_context_growth(snap(rows=sess(), caps=caps(m=200_000)))
    top = f['observation']['top_sessions'][0]
    assert top['capacity_sources'] == ['explicit'] and top['peak_pressure'] == 0.65 and top['uncached_share'] == 1.0
    (f,) = op.r03_context_growth(snap(rows=sess(), caps=caps()))
    assert f['observation']['top_sessions'][0]['peak_pressure'] is None and f['observation']['capacity_sources']['unknown'] == 1


def test_finding_validates_against_schema():
    d = op.build(None, snap=snap(rows=sess(), caps=caps(m=128_000)), rules=(op.r03_context_growth,))
    assert errors(json.loads(json.dumps(d)), SCHEMA) == []


def test_modelcaps_sources(tmp_path):
    (tmp_path / 'tokenscope').mkdir()
    (tmp_path / 'tokenscope' / 'limits.json').write_text(json.dumps(
        {'context_windows': {'x': 64000, 'both': 100000, 'bad': -1, 'str': '9', 'flt': 1.5}}), encoding='utf-8')
    (tmp_path / 'context_length_cache.yaml').write_text(
        'context_lengths:\n  both@https://a.example/v1: 500000\n  rec-model@https://a.example/v1: 272000\n'
        '  conflict@https://a.example/v1: 1\n  conflict@https://b.example/v1: 2\n  api_key: secret\n', encoding='utf-8')
    c = modelcaps.load(tmp_path)
    assert c['explicit'] == {'x': 64000, 'both': 100000}
    assert modelcaps.resolve(c, 'both') == (100000, 'explicit')        # explicit wins
    assert modelcaps.resolve(c, 'rec-model') == (272000, 'recorded')
    assert modelcaps.resolve(c, 'conflict') == (None, 'unknown')       # conflicting records
    assert modelcaps.resolve(c, 'rec') == (None, 'unknown')            # no prefix matching
    assert modelcaps.resolve(c, 'rec-model-2') == (None, 'unknown')
    assert modelcaps.load(tmp_path / 'nope') == dict(explicit={}, recorded={})
