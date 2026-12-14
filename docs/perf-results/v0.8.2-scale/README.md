# v0.8.2 scale benchmark: raw results

Raw output of `scripts/bench_dashboard.py` for the "Scale: 100k and 1M calls" section of
[performance-report-v0.8.2.md](../../performance-report-v0.8.2.md).

* `before_*` = baseline 2d9f36f (v0.8.1); `after_*` = this branch.
* `100k` = demo seed 1, 650 days (~100k calls), 5 samples. `1m` = seed 1, 6500 days (997,252 calls), 3 samples.
* Data: `python -m tokenscope demo --out DIR --days N --seed 1 --now 1797232450`.
* Run: `python scripts/bench_dashboard.py --home DIR [--repo BASE_CHECKOUT] --samples N --json OUT.json`.
* One Windows machine (see `env` in each JSON). Single runs, not interleaved; at 1M the spread is large.
