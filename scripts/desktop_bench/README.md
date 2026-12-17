# Desktop and scan benchmarks

Reproduces the v0.9 measurements in `docs/performance-report-v0.9.0.md`. Nothing here writes a Hermes file: the
server is read-only like the plugin, and `cold.sh` reads a snapshot copy.

## Desktop tab, in a real browser (`run.py`, `drive.mjs`)

Serves the real `dashboard/plugin_api.py` router with FastAPI/uvicorn (sync routes on the threadpool, as Hermes's
backend does) and loads the real `desktop/plugin.js` into Chromium through an import map. `@hermes/plugin-sdk` is
stubbed (`static/sdk.js`: Button only). One run, on a fresh server process with empty caches:

1. `cold`: first open; 2. `reopen_2s`; 3. `reopen_35s` (past the 30 s fresh TTL); 4. `reopen_after_bg_refresh`;
5. `refresh`: the Refresh button on a mounted page.

Marks (ms from mount): `any` = first section with data, `complete` = no section loading. `maxFrameGap` = longest
gap between animation frames (main-thread responsiveness). Every request's start, duration and size is recorded.

Setup (once): bundle React (`vendor-entry.js` -> `static/vendor.js`, e.g. with esbuild, `NODE_ENV=production`),
make `playwright` importable, and use a Python with `fastapi` and `uvicorn`.

    TS_BENCH_PY=<python> TS_CHROME=<chrome.exe> python run.py <repo checkout> <hermes home> <label> 35

Compare checkouts by interleaving runs (base, new, base, new, ...): cold numbers depend on the OS file cache.

## Tool-result scan with a cold OS cache (`cold.sh`, `io_tools.py`, `ucopy.py`; Windows)

    TS_SNAPSHOT=<dir with a state.db backup> TS_SCRATCH=<dir> bash cold.sh <repo checkout> <label> 7

Prints wall/CPU time and bytes read by the process for `_load_tool_results` over the window, cold then cached,
plus bytes read per query family.

## Others

- `write_cost.py REPO SCRATCH [prefill rows trials]`: ledger insert cost with and without `requests_started`,
  observer pragmas, one transaction per row, paired and interleaved.
- `bench_exposure.py NEW OLD [calls results]`: `exposure_split` old vs new on one long synthetic session; checks
  the outputs are identical.
