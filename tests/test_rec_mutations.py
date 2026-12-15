"""Mutation check for the accuracy fixtures: break one engine rule at a time (runtime monkeypatch, nothing on disk)
and require that at least one scenario in test_rec_accuracy.py fails. A mutant that survives means the fixtures
cannot see that rule being broken; each is listed in SURVIVORS with the scenario that would kill it.

    python -m pytest tests/test_rec_mutations.py -q          # per-mutation pass/fail
    python tests/test_rec_mutations.py                        # kill-rate table
"""
import inspect
import sys
import tempfile
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]

import test_rec_accuracy as acc
from tokenscope import anomalies, attrib, diagnose, modelcaps
from tokenscope import optimise as op

TOKENS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_tokens')


def after_derive(mp, fn):
    """Run `fn(snapshot)` after every Snapshot derivation (a way to corrupt what the rules see)."""
    orig = op.Snapshot._derive

    def derive(self):
        orig(self)
        fn(self)
    mp.setattr(op.Snapshot, '_derive', derive)


def m_cached_read_exclusion(mp):  # a large append that reads the whole prefix is counted as a rebuild again
    mp.setattr(op, 'APPEND', 2.0)


def m_zero_baseline_floor(mp):  # zero-baseline floor lowered to 0: any value on a ~0 baseline is "new activity"
    mp.setattr(anomalies, 'FLOORS', {k: 0 for k in anomalies.FLOORS})


def m_near_zero_off(mp):
    mp.setattr(anomalies, 'NEAR_ZERO', 0.0)


def m_min_baseline(mp):  # sparse history is scored anyway
    mp.setattr(anomalies, 'MIN_BASELINE', 1)


def m_project_threshold(mp):  # project attribution threshold dropped
    mp.setattr(op, 'R14_MIN_ATTRIBUTED', 0.0)


def m_r02_compaction(mp):  # R02 stops excluding reads that a compaction boundary follows
    after_derive(mp, lambda s: setattr(s, 'rs', [dict(r, bounded=False) for r in s.rs]))


def m_unknown_as_zero(mp):  # unknown usage counted as 0 tokens (a number) instead of unknown
    orig = op.Snapshot._derive

    def derive(self):
        self.rows = [dict(r, **{k: 0 for k in TOKENS if r[k] is None}) for r in self.rows]
        self.all_rows = [dict(r, **{k: 0 for k in TOKENS if r[k] is None}) for r in self.all_rows]
        orig(self)
    mp.setattr(op.Snapshot, '_derive', derive)


def m_overlap_demotion(mp):  # findings that only support another's problem are ranked as if independent
    orig = op.rank_key
    mp.setattr(op, 'rank_key', lambda f: orig(dict(f, _demoted=False)))


def m_idle_threshold(mp):
    mp.setattr(op, 'IDLE', 10 ** 9)
    mp.setattr(op.profile, 'IDLE_S', 10 ** 9)


def m_min_tasks(mp):  # outcome-based claims made without the minimum sample
    mp.setattr(op, 'MIN_TASKS', 0)


def m_capacity_guessed(mp):  # an unknown context window is guessed instead of left unknown
    mp.setattr(modelcaps, 'resolve', lambda caps, model: (200_000, modelcaps.EXPLICIT))


def m_no_sanitising(mp):  # corrupt ledger values reach the rules unchanged
    mp.setattr(op, '_sane', lambda r: r)


def m_r03_uncached(mp):  # R03 no longer needs the context to be mostly uncached
    mp.setattr(op, 'R03_UNCACHED', 0.0)


def m_declared_relations(mp):  # undeclared overlap (two R01 findings on one session) treated as a declared relation
    mp.setattr(op, 'ASSOCIABLE', frozenset(op.ASSOCIABLE | {frozenset(('R01',))}))


MUTATIONS = {
    'flip cached-read exclusion (R04 APPEND)': m_cached_read_exclusion,
    'zero-baseline floor = 0 (anomalies FLOORS)': m_zero_baseline_floor,
    'near-zero baseline guard off (NEAR_ZERO=0)': m_near_zero_off,
    'sparse baseline scored (MIN_BASELINE=1)': m_min_baseline,
    'drop project attribution threshold (R14)': m_project_threshold,
    'remove compaction exclusion for R02': m_r02_compaction,
    'unknown usage counted as 0': m_unknown_as_zero,
    'remove overlap demotion (rank_key)': m_overlap_demotion,
    'idle threshold never reached (R04 IDLE)': m_idle_threshold,
    'MIN_TASKS = 0 (R05/R10 outcome gate)': m_min_tasks,
    'unknown context window guessed (modelcaps.resolve)': m_capacity_guessed,
    'no sanitising of ledger values': m_no_sanitising,
    'R03 uncached-share gate = 0': m_r03_uncached,
    'undeclared overlap treated as declared (R01+R01)': m_declared_relations,
}
# mutation -> the scenario that would kill it (survivors are expected to be empty; keep this honest)
SURVIVORS = {}


def failing(mutation=None):
    """Names of the accuracy tests that fail with `mutation` applied (None: the unmodified engine)."""
    names = []
    with pytest.MonkeyPatch.context() as mp:
        if mutation:
            MUTATIONS[mutation](mp)
        for fn in acc.ALL:
            params = inspect.signature(fn).parameters
            kw = {'tmp_path': Path(tempfile.mkdtemp())} if 'tmp_path' in params else {}
            inner = pytest.MonkeyPatch()
            if 'monkeypatch' in params:
                kw['monkeypatch'] = inner
            try:
                fn(**kw)
            except BaseException as e:  # noqa: BLE001 - a crash is also "the fixtures noticed"
                if isinstance(e, KeyboardInterrupt):
                    raise
                names.append(fn.__name__.split('_')[1])
            finally:
                inner.undo()
    return names


def test_unmutated_engine_passes_every_scenario():
    assert failing() == []


@pytest.mark.parametrize('mutation', sorted(MUTATIONS))
def test_every_mutation_is_killed_by_some_scenario(mutation):
    killed = failing(mutation)
    if mutation in SURVIVORS:
        pytest.xfail(f'survivor: {SURVIVORS[mutation]}')
    assert killed, f'mutant survived: {mutation}'


if __name__ == '__main__':
    dead = 0
    for m in sorted(MUTATIONS):
        k = failing(m)
        dead += bool(k)
        print(f'{"KILLED  " if k else "SURVIVED"} {m:55} by scenarios {sorted(set(k))}')
    print(f'kill rate {dead}/{len(MUTATIONS)} = {dead / len(MUTATIONS):.0%}')
