# Performance report: v0.9.0 (branch `perf/v0.9-scaling`)

Baseline: `5d71fb7` (main at the start of this work). All numbers are from one Windows 11 machine, CPython 3.14,
SQLite as bundled. Medians unless stated. Harnesses: `scripts/bench_dashboard.py` (backend) and
`scripts/desktop_bench/` (real Chromium, real `desktop/plugin.js`, real `plugin_api.py` router on uvicorn).

## Workloads

| Name | What | Size |
|---|---|---|
| real | the author's Hermes home, read-only (scans run on an online-backup snapshot) | `state.db` 830 MB; 22,086 tool results in the last year |
| d100k | `tokenscope demo --days 650 --seed 1 --now 1797232450` | 99,873 ledger calls; 48,455 messages |
| d1m | same, `--days 6500` | 997,252 ledger calls; 484,514 messages |

Synthetic homes carry Hermes's two `messages` indexes (`idx_messages_session`, `idx_messages_session_id`), as real
Hermes creates them. Synthetic message bodies are short: **they do not reproduce the I/O cost of a real
`state.db`**, which is why the real home is reported separately and cold-cache figures are given.

## Root cause of the slow desktop tab

Ranked by measured contribution on the real home:

1. **The tool-result scan read whole session histories.** `/tools`, `/waste`, `/recommendations` and `/optimise`
   share `_load_tool_results`. For every session touched in the window it read every assistant row the session
   ever had, and lexed every terminal command with `shlex`. A long-running session cost its full history on every
   page load. `/tools` alone: 8.8 s CPU in a fresh process.
2. **Seven concurrent requests in one interpreter.** The tab fired all seven on mount. They are CPU-bound Python
   sharing the GIL, so the cheap ledger-only sections (context, usage, windows) finished together with the slowest
   analytics. At 1M calls the first section took 2.3 s even after fix 1.
3. **30 s TTL followed by a synchronous recompute.** Any reopen more than 30 s after the last one repaid the
   whole cold cost (base: 2.1–2.5 s on the real home, 36 s at 1M).
4. **No `started_at` index on the ledger.** Every date window and the "latest call" lookup scanned and sorted the
   whole ledger. This dominated at 1M: 0.19 s even on a warm page, 50 s cold in total with the scan.
5. **`exposure_split` copied a session's whole tail for each result** (`calls[k:][:later]`): O(results × calls)
   per session.

The historical 199 s at 1M was not reproduced. Base measured 50.6 s median (p95 59.6 s) here. The generator,
machine or code differed, and the 199 s is not treated as the baseline.

## Changes

| Commit | Change |
|---|---|
| `ab6815d` | Tool-result scan scoped to the window via Hermes's existing session index (detected read-only, never created). Full-scan fallback when the index is absent. Lazy exact command lexer replaces `shlex` (12,455 real commands: 1.76 s → 0.37 s; 0 mismatches over 112k inputs). |
| `1aebe64` | Bounded LRU `TTLCache` with per-key single flight and stale-while-revalidate. Routes are fresh for 30 s, then served stale (labelled `data_age_s`) for up to 15 min while one background refresh runs. `?refresh=1` never returns stale data. Both pages keep the last payload per URL **in memory only** (bounded at 32, cleared when the server reports a different profile) and paint it on remount. |
| `be9e661` + `f41a6c3` | `requests(started_at)` index on the TokenScope ledger. Built on the writer thread only when `admit()` reserves room under `TOKENSCOPE_MAX_BYTES`; fails soft and retries on the next open. Deliberately not a schema version bump, so 0.8.x still opens a 0.9 ledger. |
| `9f35feb` | `exposure_split` slices `calls[k:k+later]`. Identical output; 60k-call session 478 ms → 36 ms. |
| `978e083` | Differential tests: results whose calls were made before the window, across interleaved long sessions (mutation-checked: disabling the walk-back fails 24/30 seeds). |
| `25c520d` | Pages request the three ledger-only sections first; the four scan-backed analytics start once those answer. |

The scoped scan reads only in-window assistant rows. For each reported result whose call was made earlier, it walks
that session's earlier rows newest-first. It stops as soon as every needed call id is defined by a row newer than
the next one, so it never reads further back than the full scan's answer requires.

## Results

### Desktop tab, real Chromium (real home, warm OS cache; 3 interleaved runs each, ms)

| | base `5d71fb7` | branch |
|---|---|---|
| Cold open: first section | 54 / 59 / 70 | 48 / 48 / 54 |
| Cold open: all sections | 2250 / 2602 / 2622 | 1236 / 1300 / 1555 |
| Reopen after 2 s | 30–32 | 1–2 |
| Reopen after 35 s (past TTL) | 2135 / 2164 / 2478 | 2 / 2 / 2 |
| Refresh button, until idle | 51–53 | 56–66 |
| Longest frame gap, cold open | 146–258 | 200–267 |

### Desktop tab, real Chromium, d1m (one run each)

| | base | branch, unstaged | branch, staged |
|---|---|---|---|
| Cold: first section | 291 | 2278 | **139** |
| Cold: all sections | 49,739 | 2639 | **794** |
| Reopen after 35 s | 36,470 | 1 | 2 |
| Refresh, until idle | 163 | 172 | 326 |

The middle column is why requests are staged: without staging, the scan-backed requests held up the first paint
(2278 ms).

### Backend page (all 7 routes, fresh process; `bench_dashboard.py`)

| | d100k base | d100k branch | d1m base | d1m branch |
|---|---|---|---|---|
| Cold page | 0.799 s (p95 4.84) | **0.112 s** (p95 0.129) | 50.6 s (p95 59.6) | **0.257 s** (p95 0.274) |
| Warm page | 0.022 s | 0.011 s | 0.190 s | 0.014 s |
| Stale (past TTL) page | 0.741 s | 0.102 s | 47.1 s | 0.266 s |
| Peak RSS | 135 MB | 126 MB | 221 MB | 134 MB |

The "stale" row is a synchronous measurement: the bench calls past the TTL without the SWR path's background
worker. In the UI that case is the 2 ms reopen above.

### Tool-result scan, real snapshot, 7-day window, cold vs cached OS file cache (`cold.sh`)

| | wall (cold) | bytes read | wall (cached) |
|---|---|---|---|
| base | 8.40 s | 500 MB | 1.42 s |
| branch | 5.21 s | 239 MB | 0.70 s |

**This is the remaining weak spot.** After a reboot, or once the OS has evicted `state.db`, the analytics sections
of the first open are I/O-bound and take seconds. The primary sections do not read `state.db` and are unaffected.

## Correctness, privacy, observer

- **Analytics:** `_load_tool_results` output is identical to base on the real snapshot for windows of 1, 7, 30,
  90 and 365 days (6419 / 22,086 rows). The differential suite against the v0.8.1 reference has 195 cases, with
  and without Hermes's indexes, including NULL timestamps, reused and redefined call ids, inactive rows, and calls
  made before the window. Full suite: 1496 passed, 28 skipped; ruff clean.
- **Hermes DB:** only read. Index use is detected from `sqlite_master`. A test asserts the scoped scan never reads
  a row before the window.
- **Privacy:** no new persisted data. The desktop payload memory is a module-level `Map`; a test asserts no
  `localStorage`, `sessionStorage` or `indexedDB`. Route cache keys include the profile set, and a test covers
  stale payloads staying profile-isolated.
- **Observer:** the hook path is unchanged. The index adds one B-tree append per ledger row on the writer thread;
  paired, interleaved inserts measured no difference beyond noise (fsync-dominated, about 5 ms/row either way).
  The one-time index build takes 0.5 s at 650k rows on the writer thread. The index adds about 8.5% to the ledger.

## Ambitions vs measured

| Ambition | Measured | Status |
|---|---|---|
| Warm reopen < 100 ms | 1–2 ms (memory paint); 11–14 ms server warm page | met |
| Cold first meaningful content < 300 ms | 48–54 ms real; 139 ms d1m (warm OS cache) | met |
| Typical complete dashboard < 2 s | 1.24–1.56 s real, warm OS cache; analytics 5+ s with a cold OS cache | met warm, **not met cold** |
| 100k-call analysis < 2 s | 0.112 s cold page | met (synthetic bodies) |
| 1M-call analysis < 10 s | 0.257 s backend, 0.794 s desktop | met (synthetic bodies) |
| Observer overhead | no measurable change | met |
| Idle memory bounded | route cache LRU-bounded; page memory ≤ 32 payloads; peak RSS 221 → 134 MB at 1M | met |
| Accuracy | identical on real snapshot and differential suite | met |

## Rejected or deferred

- **`calls()` substring fast path:** reverted. No measurable gain at the call site, and it added a second parse path.
- **Prefix sums for `exposure_split`:** after the slice fix the remaining loop costs 36 ms at a 60k-call session.
  Prefix sums would also change float summation order.
- **Index as schema step 4:** reverted. A version bump made 0.8.x refuse the ledger, and upgrade steps bypass the
  disk budget.
- **Persistent derived data or materialised aggregates:** deferred. Once scans are windowed the remaining cost is
  I/O on Hermes-owned content, and an aggregate store would need invalidation across compression, retention, DB
  replacement and profiles, plus a privacy review. It is not justified by the current numbers.
- **Native acceleration:** no profile shows a CPU hotspot that warrants it.
- **Persisting page payloads (localStorage):** rejected on privacy grounds; memory only.

## Remaining debt

1. **Cold-OS-cache I/O on `state.db`** (5.2 s, 239 MB for a 7-day window). The bytes come from reading tool and
   assistant content to count characters. Options, none implemented:
   - `octet_length()` (header-only, but bytes are not characters: changes output for non-ASCII);
   - narrowing which rows need content;
   - an opt-in, content-free per-message length cache.
2. **Staging is sequential:** the analytics start only after the slowest primary section. That is fine today
   (primaries take tens of ms) but should be revisited if a primary grows.
3. **No user-facing diagnostics command yet.** `cache_stats` now reports hits, stale served, refreshes, failures
   and in-flight count, which is enough to diagnose caching. A `tokenscope doctor --perf` (timings per section,
   DB sizes, index presence, no content) would fit the architecture and is recommended for 0.9.x.
4. **The desktop harness stubs the SDK** `Button` and runs in Chrome, not the Electron shell. It measures the
   plugin's own lifecycle and requests, not host chrome.
