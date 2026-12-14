# Performance engineering report: v0.8.2 hardening

Branch `perf/v0.8.2-hardening`, based on `2d9f36f` (v0.8.1). All numbers are **synthetic** (`tokenscope demo`) unless a
row says *real home*; a real-home figure comes from one developer machine read in read-only mode and proves only that
the change holds on real data, not a general speed-up.

## Environment and method

* Windows 11 (10.0.26300), AMD64 Family 25 Model 97 (24 logical CPUs), CPython 3.14.9, local SSD.
* Datasets: `tokenscope demo --seed 1 --now 1797232450 --days 30|365` (the 365-day set is the one in
  [performance.md](performance.md): 56,081 calls, 1,460 sessions, 3 state.db files, 542 MB).
* Dashboard: `scripts/bench_dashboard.py` loads `dashboard/plugin_api.py` from a given checkout in a **fresh process
  per sample** and fires the page's seven routes at once on a thread pool (as FastAPI does for sync routes), then
  again inside the TTL (*warm*), then after dropping every cache (*stale*: what a refresh after the TTL costs).
  It counts SQLite connections, SQL statements (trace callback) and raw loader calls, measures RSS, and runs a
  separate tracemalloc pass. Before/after use the **same harness** against two checkouts (`--repo`), 7 samples each,
  run back to back. The OS file cache is warm after the first sample; these are warm-disk, cold-process numbers.
* CLI: `scripts/bench_cli.py` (wall time and peak RSS of a child process), 5 samples per command.
* Medians are reported. With n = 5..7 the worst sample is shown, not a statistical p95; with n = 14, "p95" is the
  13th sorted sample.

An early single run of the v0.8.1 page on freshly generated files took 4.9 s. It was not reproducible once the files
were in the OS cache (1.6 s), so it is not used as the baseline.

## Bottlenecks found (in order of measured impact)

1. **Dashboard route cache and single-flight locks were unbounded.** In v0.8.1 `plugin_api._cache` (route payloads,
   including `/cachebust`) and `_flight` (one lock per key) were never pruned: an expired payload was replaced only if
   the same key came back, and a lock was kept for every route x profile x days ever requested. `sources._scan` was
   capped at 8 scans, but `_scan_locks` kept locks for keys evicted while still in flight. Soak (400 refresh cycles
   switching profile and range): **948 flight locks and 132 scan locks, growing linearly**; route payloads bounded
   only because the soak's keys repeat.
2. **The tool-result scan ignored the window.** `_load_tool_results` fetched every assistant row in history
   (one point query per row: 55k SQL statements per page load on the 365-day demo) and classified every terminal
   command in history with `shlex`, so a 1-day window cost the same as all time (2.7 s on a real home). It is shared
   by `/tools`, `/waste`, `/optimise` and `/recommendations` and gates the page.
3. **Scans were retained after the page finished.** With `SCAN_TTL` the shared scans stayed in memory for 30 s after a
   load (16 MB of rows after one page load on the 365-day demo).
4. Documented defect: a Claude Code response stored mid-stream kept its partial `output_tokens` forever.

Measured and **not** a bottleneck: `/overview` (0.12 s cold; already light), JSON serialisation (10.4 KB for the whole
page), the observer callback (~6 to 7 us per call, enqueue only), connection count (45 per page: one per source file
per loader, a few ms in total).

## Changes

| Change | Why | Evidence it is correct |
|---|---|---|
| `tokenscope/ttlcache.py`: one bounded TTL + LRU cache with per-key single flight (entry and optional weight budget, expired sweep, failures shared with waiters and never cached, flight records only while computing, counters-only stats) | replaces four hand-rolled dicts with subtly different behaviour | `tests/test_ttlcache.py` (14 tests: bounds, expiry, LRU, weight, oversized values, identical/different concurrent keys, shared failure, eviction during flight, store failure, interrupted owner, TTL change) |
| Route cache = `TTLCache(256)`; `/cachebust` uses it too; `/context` never cached | bound 1 | `tests/test_dashboard_cache.py` (8 tests incl. 270 distinct keys, 300 unknown profiles, 8 concurrent identical requests -> 1 computation, profile isolation) |
| Scan cache = `TTLCache(8 entries, 2M cells)`, released 5 s after the last route finishes (a browser staggers requests; releasing at the first idle instant made each route rescan) | bounds 1 and 3; a scan larger than the budget is used once, never kept | existing `tests/test_scan_cache.py` unchanged and passing |
| Windowed tool-result scan: only sessions with a result in the window fetch assistant rows; a call defined in another session is resolved by one streamed pass, only for the fields reports read (`path` of read tools, `family` of terminal results); `shlex` only for reported results; `length(content)` only for tool rows | bottleneck 2 | differential test against a frozen copy of the v0.8.1 function (`tests/_reference_tool_results_v081.py`) over 30 seeds with cross-session and colliding call ids x 6 windows x 2 thresholds; plus exact equality on the 365-day demo and a real home for 1/7/30 days |
| `GET /diagnostics`: entries, hits, misses, coalesced, evictions, expired, failures, in-flight, waiting, wait time | spec: observable caches | test asserts no profile name, path or payload appears |
| Claude Code ingest completes stored rows (`upgraded`): raises `output_tokens`, fills unknown input parts, never lowers, no new row | defect 4 | 2 regression tests (upgrade, idempotence, older copy cannot lower, dry run) |

## Before / after

### Dashboard page (seven routes, fresh process per sample)

365-day demo: two interleaved runs of 7 samples per checkout (n = 14 each). 30-day demo: one run of 7. "p95" is the
13th of 14 sorted samples. *Staggered* sends the seven requests 150 ms apart, as a browser does.

| Dataset | Metric | v0.8.1 | v0.8.2 | Change |
|---|---|---|---|---|
| 365-day demo | cold page, median / p95 / max | 1.606 / 1.657 / 1.767 s | 1.068 / 1.090 / 1.109 s | **-34%** median |
| | stale refresh (after TTL), median | 1.572 s | 1.060 s | -33% |
| | staggered page, median / max | 1.677 / 2.953 s | 1.087 / 1.193 s | -35% |
| | warm (cached), median | 28 ms | 28 ms | 0 (`/context` and the fresh part of `/recommendations` are never cached) |
| | SQL statements per cold page | 56,182 | 1,210 | -98% |
| | SQLite connections per cold page | 45 | 45 | 0 |
| | Python heap right after the page | 16.0 MB | 16.1 MB | 0 (scans are kept through a 5 s grace) |
| | Python heap 5.5 s after the page (idle) | 16.0 MB (kept until next request after TTL) | 2.1 MB | -87% |
| | Python heap peak during the page | 85.4 MB | 85.5 MB | 0 |
| | RSS at end / peak (median) | 96 / 168 MB | 93 / 165 MB | -3% / -2% |
| 30-day demo | cold page, median / max | 0.296 / 0.307 s | 0.236 / 0.248 s | -20% |
| | SQL statements | 4,839 | 1,238 | -74% |
| | staggered page, median | 1.054 s | 1.054 s | 0 (bounded by the 0.9 s stagger itself) |
| | Python heap idle after the page | 14.9 MB | 2.1 MB | -86% |

One additional 7-sample run of v0.8.2 on the 365-day demo (run while nothing else was benchmarking) had a median of
1.076 s but a worst sample of 3.14 s; it did not reproduce in the two interleaved runs above (worst 1.11 s) and is
reported here rather than dropped. v0.8.1 shows a similar outlier (2.95 s staggered).

### Scale: 100k and 1M calls (dashboard page, fresh process per sample)

Synthetic demo, seed 1, `--now 1797232450`: 650 days = about 100k calls (963 MB), 6500 days = 997,252 calls
(9.4 GB). Baseline is 2d9f36f. 5 samples at 100k, 3 at 1M, one Windows machine.

| Dataset | Build | Cold page median | p95 | SQL per page | Python peak (tracemalloc) |
|---|---|---|---|---|---|
| 100k calls | v0.8.1 | 7.75 s | 26.3 s | 99,976 | 85 MB |
| 100k calls | v0.8.2 | 2.36 s | 2.62 s | 1,173 | 85 MB |
| 1M calls | v0.8.1 | 224 s | 413 s | 997,353 | 549 MB |
| 1M calls | v0.8.2 | 199 s | 490 s | 1,142 | 430 MB |

* **The gain does not hold at 1M calls.** Cold page is about 3.3x faster at 100k and only about 11% faster at 1M,
  which is inside the run-to-run spread of 3 samples (v0.8.2 p95 is worse than v0.8.1). Warm page is 0.07 s at
  100k and 0.74 s at 1M, the same in both builds.
* **Cold time is superlinear in data size.** For 10x the calls, v0.8.2 takes about 85x as long. The `/tools`,
  `/waste` and `/optimise` routes are 1.6 to 2.4 s at 100k and about 195 s at 1M; at 1M they are essentially the
  whole page. The fix removed per-session SQL round trips (98.8% fewer statements at 100k, 99.9% at 1M) but not whatever
  dominates here. v0.8.1 has the same cost, so this is not a regression.
* **Cause not yet identified.** It has not been profiled; do not read the cost as SQL, sorting or Python without
  that. Profiling the `tools` and `waste` routes at 1M calls is planned as a separate change.
* **Memory:** retained Python memory after a page drops from 15 MB to 2 MB at both sizes, and the 1M peak falls
  from 549 MB to 430 MB. Process RSS peak at 1M was 664 MB (v0.8.1) and 545 MB (v0.8.2).
* At 100k the cold p95 for v0.8.1 (26 s) is a single slow sample; the median is the figure to use.

### Soak: 400 refresh cycles (30-day demo, seed 1, random profile incl. 15% unknown, random 1..90 days, 4 routes at once, 20% forced expiry)

| Metric at cycle 0 / 200 / 400 | v0.8.1 | v0.8.2 |
|---|---|---|
| single-flight lock entries | 0 / 508 / 948 (unbounded) | 0 / 0 / 0 in flight (records exist only while computing) |
| scan lock entries | 0 / 61 / 132 (unbounded) | 0 / 0 / 0 in flight |
| route cache entries | 0 / 42 / 19 (never pruned; grows with distinct keys) | 0 / 42 / 19 (cap 256, expired swept) |
| scan cache entries | 0 / 8 / 8 (cap 8, no size budget) | 0 / 8 / 8 (cap 8 and 2M cells) |
| Python heap (tracemalloc, after gc) | 0 / 15.3 / 7.2 MB, max 25 MB | 0 / 15.2 / 6.9 MB, max 25 MB |
| RSS | 52 / 190 / 175 MB | 54 / 161 / 166 MB |
| open handles / threads | 207 / 1, flat | 207 / 1 -> 209 / 2, flat (the idle-release timer) |
| error responses (unknown profiles, expected) | 236 | 236 |

During continuous use the scan cache sits at its cap in both versions, so the heap is similar (v0.8.1 already capped
scans at 8). What changes: lock/flight bookkeeping no longer grows with every key seen, route payloads have a hard
cap, scans also have a size budget, and an idle dashboard drops its scans (2.1 MB vs 16 MB held). RSS is reported but is not leak evidence (allocator arenas are
not returned to the OS); the entry counts and the tracemalloc series are.

### Tool-result scan alone (3 samples, median)

| Home, window | v0.8.1 | v0.8.2 | rows |
|---|---|---|---|
| real home, 1 day | 2.68 s | 0.73 s | 1,399 |
| real home, 7 days | 2.75 s | 1.39 s | 9,633 |
| real home, 30 days | 2.76 s | 2.40 s | 27,454 |
| 365-day demo, 7 days | 1.43 s | 0.95 s | 1,446 |

Rows are identical to v0.8.1 in every case.

### CLI, 365-day demo (5 samples, median wall / peak RSS)

| Command | v0.8.1 | v0.8.2 |
|---|---|---|
| `waste --days 7` | 1.70 s / 74 MB | 1.11 s / 68 MB (-35%) |
| `tools --days 7` | 1.64 s / 73 MB | 1.11 s / 67 MB (-32%) |
| `optimise --days 7` | 1.77 s / 121 MB | 1.23 s / 122 MB (-31%) |
| `profile --days 7` | 1.65 s / 114 MB | 1.16 s / 115 MB (-30%) |
| `today` | 1.64 s / 74 MB | 1.13 s / 68 MB (-31%) |

### Observer

`observer.py` and `core.py` are unchanged. `benchmarks/observer.py` (80 paired trials, enqueue vs no-op): 5.9 us
(v0.8.1) and 7.1 us (v0.8.2) median; with identical code that difference is run-to-run noise.

## Independent review

A separate reviewer profile (Claude Opus, read-only, given the diff and the helpers it calls) reported 4 high and
11 medium/low findings and the verdict *ship after fixes*. Resolved:

* H1/H2 `_upgrade` bypassed `sdk.validate` and the ledger size cap: it now uses only validated, normalised events,
  calls `admit`/`maintain` like `record_many`, and writes in batches of 500.
* H3 a weigh/store failure stranded a flight: the flight is now released in `finally`.
* H4 a `KeyboardInterrupt` in the computing thread was re-raised in every waiter: waiters now retry.
* H5 scans released at the first idle instant made a browser's staggered requests rescan: 5 s grace (measured above).
* H6/H8/H9 differential coverage and ordering: SQLite storage-class ordering for mixed-type ids, an exact regex
  prefilter used only for plain ids, and a generator with dirty ids, NULL names and real commands (40 seeds).
  A mutation (first-wins instead of last-wins) makes the test fail.
* H10 input parts could be filled under a known total: the input group is filled only as a whole.
* H11 a locked ledger during upgrade failed an ingest that had committed: reported in `issues`, never raised.
* H13 unused `accept`/`old` API removed.

Accepted as is: H7 (sessions with only unnamed results are skipped; v0.8.1 drops those rows too), H12 (`/diagnostics`
counters are process-wide, not per profile: they hold no names), H14 (stats computed under the guard; cheap),
H15 (tests use a fixed clock where timing matters). The reviewer's suggestion to split the Claude Code fix into its
own PR is left to the maintainer; it is a separate commit.

## Rejected or deferred, and why

* **Incremental / derived aggregates (Phase E): deferred.** After the windowed scan, the cold page is 1.1 s on 56k
  calls and the remaining time is the state.db sequence read, not ledger aggregation (ledger loads are 5 of the 13
  loader calls and ~0.1 s). A persistent derived layer would add a migration, crash-safety and invalidation surface for
  a gain we cannot yet show. The 1M-call run above shows a superlinear cost in the tool-result routes; a profile at
  that size is the next step and decides whether this layer is justified.
* **Indexes on Hermes `state.db`: not allowed** (Hermes-owned). The sequence query sorts `(session_id, timestamp, id)`
  with a temp B-tree; it is the largest remaining cost and needs a Hermes-side index to go away.
* **Ledger indexes:** `EXPLAIN QUERY PLAN` shows the ledger window queries already use `idx_requests_started`; no
  index added.
* **Frontend changes: none.** Code review of `dashboard/dist/index.js` and `desktop/plugin.js`: each section fetches
  and renders on its own (no `Promise.all`), so `/overview` (0.12 s) is visible before the deep routes; stale
  responses are dropped (`live` flag); Refresh is disabled while busy; there is no polling timer to make
  visibility-aware. Browser metrics were not measured in this release (see limits).
* **Native acceleration (Rust): not justified.** The remaining profile is SQLite I/O and sorting inside the C library
  and `shlex` on reported results only; neither is a pure-Python hot loop that a native module would remove, and a
  native wheel would break the zero-dependency, pure-Python plugin install.
* **Threads / multiprocessing for scans: rejected.** Scans are GIL-bound Python plus SQLite; the win came from doing
  less work, not more workers.

## Limits (not tested in this release)

* No large Claude Code transcript set was benchmarked. 100k and 1M synthetic calls were (see Scale above): at 1M
  the cold page is still about 200 s, the 3.3x gain at 100k does not carry over, and the cause is not yet profiled.
* No browser measurements (time to first content, heap, DOM, long tasks): Playwright was not run.
* Results are from one Windows machine; Linux and macOS ran the test suite in CI only.
* `p95` with 5..7 samples is the worst sample.
* The figures are a local proxy of token use, never provider billing or quota.

## Reproduce

```bash
python -m tokenscope demo --out /tmp/ts365 --days 365 --seed 1 --now 1797232450 --force
git worktree add --detach /tmp/ts-base 2d9f36f                      # the baseline checkout
python scripts/bench_dashboard.py --home /tmp/ts365 --repo /tmp/ts-base --samples 7 --json base.json   # run each pair twice,
python scripts/bench_dashboard.py --home /tmp/ts365 --samples 7 --json new.json                         # interleaved
python scripts/bench_dashboard.py --home /tmp/ts30 --soak 400 --json soak.json   # and with --repo /tmp/ts-base
python scripts/bench_cli.py -- waste --days 7 --home /tmp/ts365 --json
pytest tests/test_ttlcache.py tests/test_dashboard_cache.py tests/test_tool_results_differential.py
```
