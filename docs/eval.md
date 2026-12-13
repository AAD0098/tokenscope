# Regression eval harness

`tokenscope eval run|compare|list` runs a fixed task suite against one configuration, then compares two runs on pass
rate, cost, wall time and time to first chunk, so a model, prompt or routing change can gate CI. Everything is a
**measured difference on this machine, association not proof**; weighted units are a proxy, not billing.

## Suite file

```json
{
  "suite": "smoke",
  "config": {"label": "baseline", "env": {"MODEL": "model-a"}},
  "tasks": [
    {"id": "fix-parser", "cmd": ["python", "agent_task.py"], "check": ["python", "-m", "pytest", "-q"],
     "cwd": "work", "timeout_s": 600, "repeats": 5, "llm": true}
  ]
}
```

Unknown keys are rejected at every level. `suite`, `config.label`, task `id`s are identifiers (letters, digits, `_.:/@+-`).
`cmd`/`check` are argv lists (never a shell; NUL characters are rejected). `cwd` must be a relative path inside the suite
directory (absolute paths and `..` are rejected) and is resolved against the suite file. A relative `argv[0]` containing a
separator is resolved by the OS against the parent's cwd, not the task's `cwd`. `timeout_s` (default 600) applies to
`cmd` and to `check` separately. `repeats` (default 1) is the number of attempts. `llm: false` declares that the task
makes no model calls (its cost is then 0 by declaration).

An attempt **passes** when `check` exits 0 (run only if `cmd` exited 0), or when `cmd` exits 0 and there is no `check`.
A timeout is a failure with reason `timeout`; reasons are `passed`, `cmd_failed`, `check_failed`, `timeout`, `cannot_run`.
A timeout kills the child and, best effort, its descendants: on POSIX the child runs in its own session and the process
group is killed; on Windows `taskkill /T /F` is used. A descendant that escapes (daemonised, own group) survives, and its
LLM calls would land in the next attempt's time window and be attributed to it, inflating that attempt's cost. The same
applies to descendants a command leaves running after it exits normally: they are never killed. Run ids are file names
(`[A-Za-z0-9][A-Za-z0-9_.@+-]*`, no `..`, not ending in `.json`); on Windows `R1` and `r1` name the same manifest.

**Windows:** `.cmd`/`.bat` shims (`npx`, `npm`, ...) are not found without a shell and give `cannot_run`; use the full path
or `["cmd", "/c", "npx", ...]` explicitly. Environment names are case-insensitive there, so `config.env` keys that differ
only by case (`Path` vs `PATH`) are rejected.

## Run

```
tokenscope eval run SUITE [--label L] [--run-id ID] [--home H] [--json] [--show-output]
```

Attempts run one at a time (task order, then repeats). `--label` overrides `config.label`. Child stdout/stderr go to
`DEVNULL` (`--show-output` passes them to your terminal; they are never stored). `run` exits 0 when the suite ran to
completion, whatever passed; 3 on a bad suite or unusable store.

**Stored:** per attempt, one outcome in the [outcome store](outcomes.md) (id `<run>.<task>.<n>`, kind `eval`, labels
`suite`, `run`, `task`, `attempt`, `config`, plus the attempt's time window), so `tokenscope outcomes --group-by label:config`
works on eval data; and a manifest `<home>/tokenscope/eval/<run_id>.json` with the suite name, the suite sha256 (canonical
JSON without `config`), the label, env **keys with the sha256 of each value** (unsalted: a low-entropy value can be confirmed by guessing, so do not put secrets in `config.env`), times, and per attempt: task, attempt, pass,
reason, exit codes, and the cost block. **Never stored:** prompts, responses, child output, env values.

## Cost per attempt

The ledger rows (all profiles, every kind, successful calls) whose `started_at` lies in `[attempt start, attempt end]` are
joined to the attempt and weighted with the existing proxy (`diagnose.DEFAULT_WEIGHTS` and your `multipliers`).

- **No rows in the window: cost is unknown** (`null`), not 0, unless the task has `"llm": false`.
- **Any row without reported usage: cost is unknown** and the rows are counted (`unknown_calls`).
- Failed main calls in the window are counted separately (`failed_calls`), not priced.
- Token totals are given for known attempts only; TTFC samples come from recorded `first_chunk_at`.

**Caveat:** attribution is by time. Attempts are sequential so windows do not overlap, but any unrelated Hermes
activity in the same home during an attempt is attributed to it. Run evals on an otherwise idle home.

## Compare

```
tokenscope eval compare BASE HEAD [--json] [--strict] [--allow-suite-change] [--home H]
```

`BASE`/`HEAD` are run ids (under `--home`) or manifest paths; an argument is a path only if it contains a separator or
ends in `.json`. Run ids are file names: `[A-Za-z0-9][A-Za-z0-9_.@+-]{0,127}`, no `..`, so `feat/x` is refused (exit 3).
A malformed manifest is also exit 3, never 1. Runs with different suite hashes are refused (exit 3)
unless `--allow-suite-change`.

| Metric | Method |
|---|---|
| `pass_rate` | difference head - base with a Newcombe 95% interval (`anomalies.newcombe`) |
| `cost_per_attempt` | bootstrap 90% interval (`experiment.bootstrap`) of the mean weighted units over attempts with known cost; unknown attempts are excluded and reported (`unknown_excluded`) |
| `wall_time_s` | same bootstrap on attempt durations; medians shown |
| `ttfc_s` | same, on time-to-first-chunk samples when latency rows exist; `not measured` otherwise |

Verdict per metric: **regression** / **improvement** when the interval excludes 0 and the change is material (pass rate
10 points; cost, wall time, TTFC 10% of the base mean); **no detectable change** otherwise (this includes a statistically clear change below the materiality threshold); **inconclusive** when either
side has fewer than 10 samples, more than 20% of attempts have unknown cost, or the estimate is material but its interval
spans 0. Per-task pass rates are listed (and `regressed_tasks`) but are informational: many tasks means many comparisons.
Intervals are fixed by the shared helpers (95% / 90%).

Exit codes: **0** no regression, **1** any metric regressed, **3** input/config error (unreadable manifest, suite hash
mismatch), **4** nothing regressed but a metric is inconclusive and `--strict` is set.

## List

`tokenscope eval list [--home H] [--json]`: run id, suite, label, passes/attempts, start time.

## CI example

```
tokenscope eval run suite.json --label baseline --run-id base-$SHA   # on the pinned baseline model
tokenscope eval run suite.json --label candidate --run-id head-$SHA  # same suite, candidate model via config.env
tokenscope eval compare base-$SHA head-$SHA --strict                 # fails the job on regression or inconclusive
```

Both runs must use the same `--home` (compare reads manifests from it) and that home's ledger should be otherwise idle, or
unrelated calls are attributed to attempts. A run id already present in the outcome store or as a manifest is refused
before any attempt runs.

Use two suite files that differ only in `config` (label/env) so the suite hash matches.
