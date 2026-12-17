# Performance report: v0.9.0 (branch `perf/v0.9-scaling`)

Baseline: `5d71fb7` (main at the start of this work). Final code: `5936544`. All numbers are from one Windows 11 machine, CPython 3.14,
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
| `1aebe64` | Bounded LRU `TTLCache` with per-key single flight and stale-while-revalidate. Routes are fresh for 30 s, then served stale (labelled `data_age_s`) for up to 15 min while one background refresh runs. `?refresh=1` never returns stale data. Both pages keep the last payload per URL **in memory only** (bounded at 32) and paint it on remount. |
| `be9e661` + `f41a6c3` | `requests(started_at)` index on the TokenScope ledger. Built on the writer thread only when `admit()` reserves room under `TOKENSCOPE_MAX_BYTES`; fails soft and retries on the next open. Deliberately not a schema version bump, so 0.8.x still opens a 0.9 ledger. |
| `9f35feb` | `exposure_split` slices `calls[k:k+later]`. Identical output; 60k-call session 478 ms → 36 ms. |
| `978e083` | Differential tests: results whose calls were made before the window, across interleaved long sessions (mutation-checked: restricting assistant rows to the window fails 30/30 seeds). |
| `25c520d` | Pages request the three ledger-only sections first; the four scan-backed analytics start once those answer. |
| `5936544` | Review fixes. Remembered payloads are painted only once this mount's `/context` confirms the same profile (the module outlives host profile switches). A late answer never replaces a newer remembered payload. Analytics wait until the primaries answered for this nonce. Behavioural Node tests of `useApi` for both pages (they fail on the previous code), plus a lexer differential test against the eager `shlex` reference. |

What the scoped scan reads: tool results inside the window, found through `idx_messages_session(session_id,
timestamp)`. For each session with a result there, it reads the `tool_calls` of all of that session's assistant
rows, plus `content` only for in-window rows and only in sessions with a big result. Earlier calls are needed
because a result inside the window can answer a call made before it.

## Results

### Desktop tab, real Chromium, real home (final code `5936544`; 3 interleaved runs each, ms)

| | base `5d71fb7` | branch |
|---|---|---|
| Cold open: first section | 387 / 111 / 247 | 340 / 46 / 155 |
| Cold open: all sections | 9560 / 2318 / 6924 | 1664 / 1216 / 1475 |
| Reopen after 35 s (past TTL): first section | 37 / 29 / 30 | 11 / 11 / 10 |
| Reopen after 35 s: all sections | 2529 / 2118 / 2228 | 60 / 49 / 48 |

An earlier set of three branch-only runs, the first straight after the full test suite had evicted `state.db` from
the OS cache, completed the cold open in **22,545 / 1494 / 9615 ms**; the first section showed in 1456 / 46 / 77 ms.
Cold-OS-cache opens remain slow on both versions (see the scan table below). Warm reopens on the final code take
7–14 ms to the first section and 37–53 ms to complete; they wait for `/context` to confirm the profile. An
intermediate build without that check painted in 1–2 ms. Refresh, until idle: 53 ms in two runs and 998 ms in one.

### Desktop tab, real Chromium, d1m (ms)

| | base | branch, unstaged | branch, staged | final (2 runs) |
|---|---|---|---|---|
| Cold: first section | 291 | 2278 | 139 | 130 / 255 |
| Cold: all sections | 49,739 | 2639 | 794 | 1269 / 1126 |
| Reopen after 35 s: all sections | 36,470 | 1 | 2 | 20 / 20 |

Without staging, the scan-backed requests held up the first paint (2278 ms). The final build completes later than
the staged build (about 1.1–1.3 s vs 0.8 s) because the analytics now wait until every primary section has answered
for the current request. Runs are single and noisy; this has not been isolated further.

### Backend page (all 7 routes, fresh process; `bench_dashboard.py`)

| | d100k base | d100k branch | d1m base | d1m branch |
|---|---|---|---|---|
| Cold page | 0.799 s (p95 4.84) | **0.112 s** (p95 0.129) | 50.6 s (p95 59.6) | **0.257 s** (p95 0.274) |
| Warm page | 0.022 s | 0.011 s | 0.190 s | 0.014 s |
| Stale (past TTL) page | 0.741 s | 0.102 s | 47.1 s | 0.266 s |
| Peak RSS | 135 MB | 126 MB | 221 MB | 134 MB |

The "stale" row is a synchronous measurement: the bench calls past the TTL without the SWR path's background
worker. In the UI that case is the reopen row above.

### Tool-result scan, real snapshot, 7-day window, cold vs cached OS file cache (`cold.sh`)

| | wall (cold) | bytes read | wall (cached) |
|---|---|---|---|
| base | 8.40 s | 500 MB | 1.42 s |
| branch | 4.15–5.21 s (3 runs) | 239 MB | 0.56–0.70 s |

**This is the remaining weak spot.** After a reboot, or once the OS has evicted `state.db`, the analytics sections
of the first open are I/O-bound and take seconds. The primary sections do not read `state.db` and are unaffected.

## Correctness, privacy, observer

- **Analytics:** `_load_tool_results` output is identical to base on the real snapshot for windows of 1, 7, 30,
  90 and 365 days (6419 / 22,086 rows). The differential suite against the v0.8.1 reference has 195 cases, with
  and without Hermes's indexes, including NULL timestamps, reused and redefined call ids, inactive rows, and calls
  made before the window. A lexer differential checks 20,000 generated commands against the old `shlex` path. Full
  suite: 1506 passed, 28 skipped; ruff clean.
- **Hermes DB:** only read (`mode=ro`). Index use is detected from `sqlite_master`; no index is created there.
- **Privacy:** no new persisted data. The desktop payload memory is a module-level `Map`; a test asserts no
  `localStorage`, `sessionStorage` or `indexedDB`. Route cache keys include the profile set, and a test covers
  stale payloads staying profile-isolated. On the page, a remembered payload is painted only for the profile the
  server has just confirmed. A behavioural test switches profiles with the module loaded.
- **Observer:** the hook path is unchanged. The index adds one B-tree append per ledger row on the writer thread;
  paired, interleaved inserts measured no difference beyond noise (fsync-dominated, about 5 ms/row either way).
  The one-time index build takes 0.5 s at 650k rows on the writer thread. The index adds about 8.5% to the ledger.

## Ambitions vs measured

| Ambition | Measured | Status |
|---|---|---|
| Warm reopen < 100 ms | 37–60 ms to complete, 7–14 ms first section (real home) | met |
| Cold first meaningful content < 300 ms | 46–340 ms real home; 130–255 ms d1m; up to 1.5 s with a cold OS cache | met warm, **not met cold** |
| Typical complete dashboard < 2 s | 1.2–1.7 s real home, warm OS cache; 9.6–22.5 s with a cold OS cache | met warm, **not met cold** |
| 100k-call analysis < 2 s | 0.112 s cold page | met (synthetic bodies) |
| 1M-call analysis < 10 s | 0.257 s backend, 1.1–1.3 s desktop | met (synthetic bodies) |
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
- **Backward walk for pre-window calls (`define_back`):** read in-window assistant rows, then walk each session
  backwards only until the needed call ids were defined. It produced identical output on the real snapshot and
  passed the differential suite, but measured worse: 290 MB read vs 239 MB, and 4.26 / 5.55 s cold vs 4.25 / 4.15 s.
  Not shipped.
- **Persisting page payloads (localStorage):** rejected on privacy grounds; memory only.

## Remaining debt

1. **Cold-OS-cache I/O on `state.db`** (4–5 s, 239 MB for a 7-day window; the desktop's first open after a reboot
   was measured at up to 22.5 s). The bytes come from tool and assistant content read to count characters, and from
   every assistant row's `tool_calls` in touched sessions. Options, none implemented:
   - `octet_length()` (header-only, but bytes are not characters: changes output for non-ASCII);
   - narrowing which rows need content;
   - an opt-in, content-free per-message length cache.
2. **Staging is sequential:** the analytics start only after the slowest primary section has answered. With a
   cold OS cache the first section was measured at up to 1.5 s, so this gate delays the analytics too.
3. **Diagnostics are cache-only.** `GET /diagnostics` (from 0.8.2) now also counts `stale_served` and `refreshes`.
   It does not report route timings, DB sizes or index presence; those would localise the cold-I/O case above
   without exposing content. Recommended for 0.9.x as `tokenscope doctor --perf`; not built in this phase.
4. **The desktop harness stubs the SDK** `Button` and runs in Chrome, not the Electron shell. It measures the
   plugin's own lifecycle and requests, not host chrome.
