"""Old vs new exposure_split on one long session: identical output, time. usage: bench_exposure.py NEW OLD [calls] [results]"""
import importlib
import random
import sys
import time

new_repo, old_repo = sys.argv[1], sys.argv[2]
C = int(sys.argv[3]) if len(sys.argv) > 3 else 20000
R = int(sys.argv[4]) if len(sys.argv) > 4 else 5000


def load(repo):
    for k in [k for k in sys.modules if k == 'tokenscope' or k.startswith('tokenscope.')]:
        del sys.modules[k]
    sys.path.insert(0, repo)
    m = importlib.import_module('tokenscope.optimise')
    sys.path.remove(repo)
    return m


rng = random.Random(3)
starts = sorted(rng.uniform(0, 1e6) for _ in range(C))
calls = [dict(input_tokens=rng.choice([0, 5000, 90000]), cached_input_tokens=rng.choice([None, 0, 4000, 80000]),
              cache_write_tokens=rng.choice([None, 0, 3000])) for _ in range(C)]
rs = [dict(session='s', chars=rng.randint(0, 400000), later_calls=rng.randint(0, 40),
           ts=rng.choice([None, rng.uniform(0, 1e6)])) for _ in range(R)]


class S:
    def calls_index(self):
        return {'s': (starts, calls)}


out = {}
for name, repo in (('old', old_repo), ('new', new_repo)):
    m = load(repo)
    t = time.perf_counter()
    out[name] = m.exposure_split(S(), rs)
    print(f'{name}: {time.perf_counter() - t:.3f}s')
print('identical' if out['old'] == out['new'] else f'DIFFERENT {out}')
