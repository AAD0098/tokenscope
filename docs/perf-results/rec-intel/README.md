# `tokenscope optimise`: baseline vs recommendation-intelligence branch

| dataset | calls in window | engine | load s | rules s | build s | peak MB | findings / groups |
|---|---|---|---|---|---|---|---|
| 10K demo, 7-day window | 1,083 | baseline 8bd3351 | 0.28 (0.27-0.28) | 0.02 (0.02-0.02) | 0.02 (0.02-0.02) | 114 (114-116) | 7 / n/a |
| 10K demo, 7-day window | 1,083 | this branch | 0.28 (0.27-0.33) | 0.03 (0.03-0.03) | 0.03 (0.03-0.03) | 115 (115-116) | 8 / 4 |
| 10K demo, 66-day window (whole ledger) | 10,231 | baseline 8bd3351 | 1.65 (0.56-1.84) | 0.48 (0.13-0.54) | 0.54 (0.18-0.76) | 129 (128-130) | 9 / n/a |
| 10K demo, 66-day window (whole ledger) | 10,231 | this branch | 1.64 (0.56-1.74) | 0.74 (0.24-0.92) | 0.84 (0.24-0.97) | 137 (137-138) | 8 / 5 |
| 100K demo, 7-day window | 1,070 | baseline 8bd3351 | 1.85 (1.83-1.90) | 0.02 (0.02-0.02) | 0.02 (0.02-0.02) | 130 (130-131) | 8 / n/a |
| 100K demo, 7-day window | 1,070 | this branch | 1.87 (1.83-1.87) | 0.03 (0.03-0.04) | 0.04 (0.03-0.04) | 130 (130-131) | 7 / 4 |
| 100K demo, 366-day window (cap; 56K of the 100K calls) | 56,248 | baseline 8bd3351 | 3.82 (3.67-6.80) | 0.89 (0.85-1.05) | 1.05 (0.96-1.09) | 276 (276-277) | 9 / n/a |
| 100K demo, 366-day window (cap; 56K of the 100K calls) | 56,248 | this branch | 3.87 (3.78-4.03) | 1.46 (1.43-1.60) | 1.73 (1.70-1.90) | 320 (319-321) | 8 / 5 |
| sparse (254 calls over 66 days, no state.db) | 254 | baseline 8bd3351 | 0.29 (0.28-0.30) | 0.03 (0.03-0.03) | 0.03 (0.03-0.03) | 111 (111-112) | 7 / n/a |
| sparse (254 calls over 66 days, no state.db) | 254 | this branch | 0.28 (0.28-0.29) | 0.04 (0.04-0.04) | 0.04 (0.04-0.04) | 111 (111-111) | 6 / 3 |
| malformed (10K demo + NULL usage/ids/model/end, corrupt json, truncated state.db) | 10,231 | baseline 8bd3351 | 0.43 (0.43-0.44) | 0.12 (0.11-0.12) | 0.13 (0.13-0.16) | 127 (127-127) | 9 / n/a |
| malformed (10K demo + NULL usage/ids/model/end, corrupt json, truncated state.db) | 10,231 | this branch | 0.44 (0.43-0.46) | 0.18 (0.18-0.19) | 0.24 (0.23-0.25) | 136 (136-136) | 8 / 5 |

Median (min-max) of 5 samples, in seconds / MB. Every sample is a fresh interpreter; the two engines alternate
(baseline, branch, branch, baseline, ...) on the same machine (Windows 11, Python 3.14, laptop NVMe, other processes
idle but not controlled). Raw per-sample JSON, including per-rule timings, is in the `*.json` files here.

* **baseline** = commit 8bd3351 (the pre-change parent; worktree at `C:/tmp/tsbench-rec-base`), **this branch** = feat/rec-intel-q-p.
* **load** = `Snapshot(...)` (ledger, state.db, tool-result scan, derived fields). **rules** = the sum of every rule in
  `optimise.RULES` on that snapshot. **build** = `optimise.build(snap=...)`: the rules plus overlap marking, grouping,
  ranking, coverage and capabilities. Peak MB is the process peak working set (31-32 MB of it is the interpreter and imports).
* Data is synthetic: `tokenscope demo --seed 1 --now 1800000000 --days 66` (10,231 calls) and `--days 650` (99,873 calls).
  The engine caps a window at 366 days, so the "100K" wide window holds 56,248 calls (the rest is older than the window).
  Sparse and malformed homes are derived from the 10K demo by `scripts/bench_optimise.py --make sparse|malformed`.
* SQLite connections opened while the rules and `build` ran: **0** in every run, for both engines (no rule scans a ledger).
  `tests/test_rec_accuracy.py::test_rules_run_on_the_snapshot_only_no_connection_no_loader_call` enforces it.
* Noise: the 10K wide-window "load" ranges 0.56-1.84 s for both engines (a bimodal cold/warm file-cache effect, not the
  engine); compare medians within a row pair, not across datasets. The 7-day windows are dominated by load (0.3-1.9 s);
  their rules take 20-40 ms.

## Result

* **Loading is unchanged**: 1.64 vs 1.65 s (10K wide), 3.87 vs 3.82 s (100K wide), within noise.
* **Rule execution is slower**: +54% on 10K wide (0.48 -> 0.74 s) and +64% on 100K wide (0.89 -> 1.46 s); `build` is +65% at
  100K (1.05 -> 1.73 s). End to end (load + build) the 100K wide run is 4.87 -> 5.60 s (+15%).
* **Peak memory is higher**: +8 MB at 10K (129 -> 137) and +44 MB at 100K wide (276 -> 320, +16%).
* Where the extra rule time goes (100K wide, per-rule medians): the two new rules R13 (+0.22 s, per-call timing groups) and
  R15 (+0.05 s); R01 0.11 -> 0.33 s (exposure split and compaction boundaries per finding); R02 0.05 -> 0.09 s (discovery
  repeats, write/command modifiers); R03 0.02 -> 0.07 s (per-call model capacity). The other rules are unchanged.
* Where the extra memory likely comes from (inferred from the code, not profiled): the snapshot now keeps every main-call
  latency row (`latency_rows`) for R13, where the baseline kept only the failed ones; 44 MB / 56K rows is about 0.8 KB per row.
* Both engines survive the malformed home; the branch is also +50% in rules there (0.12 -> 0.18 s).
