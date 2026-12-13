# Context compression experiments

`tokenscope compress-experiment plan|run|report|list` measures the **quality cost** of pruning, summarising or
compressing context, per task type, before you adopt any setting. It runs one task suite ([eval suite](eval.md)) under
several *arms*, paired and order-balanced, and compares each arm with a baseline. Everything is an **EXPERIMENT on this
machine; paired association, not proof; weighted proxy units, not money**.

TokenScope never edits Hermes config. An arm is applied by *your* task command, which receives the arm through its
environment: `TOKENSCOPE_ARM=<label>` plus the arm's own `env`.

## Experiment file

```json
{
  "experiment": "prune-trial",
  "suite": "suite.json",
  "baseline": "full",
  "arms": [
    {"label": "full", "env": {}},
    {"label": "prune-50", "env": {"MY_WRAPPER_PRUNE": "0.5"}, "kind": "prune"}
  ],
  "blocks": 3,
  "task_types": {"fix-parser": "code", "summarise-doc": "writing"},
  "margin": 0.05,
  "cooldown_s": 0
}
```

Strict: unknown keys, duplicate keys, `NaN`, files over 1 MiB and bad values are refused (exit 3) before anything runs.
`experiment` and arm labels are letters, digits, `_` and `-`. 2-6 arms; `baseline` must be one of them; `kind` is
`prune`, `summarise`, `compress` or `other`. `suite` is relative to the experiment file, no `..`, no absolute path. Arm
`env` is merged over the suite's `config.env` with the same checks as eval (NUL, names differing only by case);
`TOKENSCOPE_ARM` is always set, cannot be overridden, and takes part in the case-clash check (a suite `config.env`
naming it in any case is refused). Every suite task needs an entry in `task_types`; a task
without one is grouped as `untyped` with a warning. `blocks` (default twice the number of arms) is how many times the whole suite runs per arm; `plan` and `run` warn when it is
not a multiple of the number of arms (the arm order is then not fully balanced);
`margin` (default 0.05) is the non-inferiority margin on pass rate; `cooldown_s` sleeps between arm-blocks.

## Plan

`compress-experiment plan FILE` prints, per block, the arm order (block *b* rotates the arm list by *b*, so two arms
alternate AB, BA, AB), the total attempts and how many are LLM attempts (tasks not declaring `"llm": false`). It runs
nothing and states that running spends model quota. It also prints the fewest paired attempts per arm at which a result with
zero discordance can show non-inferiority at the configured margin (73 at the default 0.05; the Newcombe half of the
interval is the binding one), and any discordance needs more.

## Run

```
tokenscope compress-experiment run FILE [--confirm-spend] [--restart --force] [--show-output] [--home H]
```

Refuses (exit 3) unless `--confirm-spend` when any task is an LLM task. Each arm-block is one eval run
(`<experiment>.<arm>.b<n>`, label = arm) executed in-process. The experiment manifest
`<home>/tokenscope/compress/<experiment>.json` holds the experiment file sha256, the suite sha256, the schedule, run ids
and a status per run, and env **keys with the sha256 of each value** (as eval does; unsalted, so keep secrets out).
Never stored: prompts, responses, child output, env values.

**Resumable:** re-running skips an arm-block only when its eval manifest exists **and** matches: same suite hash, label
equal to the arm, and the same env keys and value hashes (suite `config.env` + arm `env` + `TOKENSCOPE_ARM`). A mismatch
(for example an arm `env` edited after a run) exits 3 and is never reported as complete. If the experiment manifest is
missing but eval manifests for its run ids exist, `run` refuses unless `--force`. Skips are announced. An arm-block that crashed after
recording outcomes but before its manifest is refused loudly (`already exists`), never double counted. Changing the
experiment file blocks a plain resume. `--restart` refuses when manifests exist unless `--force`; with `--force` it starts a
new generation of run ids (skipping any id that already owns recorded outcomes) (`...b<n>.r<k>`), keeping the old eval runs.

## Report

`compress-experiment report ID [--resamples 2000] [--seed 0] [--json]`. Per arm and task type: attempts, pass rate
(Wilson 95%), cost per attempt (known attempts only, unknown counted), cost per verified success (**undefined** when
there are zero passes). For each non-baseline arm and task type:

- Attempts are **paired** by (block, task, attempt). Discordant counts (arm-only pass, baseline-only pass) are shown.
- Quality difference = arm pass rate - baseline pass rate over the pairs. Its 95% interval is the **hull** (the wider
  of each end) of a seeded bootstrap that resamples *tasks* (all of a task's pairs together) and the Newcombe (1998,
  method 10) interval for a paired difference of proportions computed from the discordant counts. The Newcombe part
  treats attempts as independent, the bootstrap respects task clustering; the hull is deliberately conservative, so a
  run with no discordance at all still has a wide interval unless there are many attempts.
- Cost change = mean paired difference in weighted units over pairs where both attempts have known cost, with a seeded
  bootstrap over tasks. Unknown cost is never 0. The report shows known pairs/total pairs and known tasks/total tasks;
  with no known pair, cost change is absent.
- Runs whose eval manifest is missing, or whose suite hash, label or environment (the arm's stored env hashes and the `TOKENSCOPE_ARM` hash) differs from the experiment
manifest, are listed
  (`missing_runs`, `invalid_runs`) and left out. The per-arm cells include attempts left unpaired by that, and the
  text report says so.

**Verdicts** (from the quality interval): `quality cost detected` when the upper bound is below 0; `non-inferior within
margin` when the lower bound is at least `-margin`; otherwise `inconclusive`. Fewer than 10 paired tasks or fewer than 30 paired attempts: `too little
data`. **Recommendation, per task type only:** an arm is recommended for a type when it is non-inferior, the upper
bound of its cost change is below 0, *and* the cost evidence is sufficient: known-cost paired tasks are at least 10 and at
least 80% of the paired tasks, **and** known-cost pairs are at least 80% of all paired attempts. Otherwise `no recommendation for <type>`. There is never a global recommendation
across types. With several eligible arms the one with the lowest point cost change is named and all are listed.

`--resamples` must be 100-100000 (exit 3 otherwise). A malformed manifest exits 3. `--json` has `schema: tokenscope.compress.v1`. Report always exits 0 for a readable experiment, 3 for bad input.
`list` shows experiments with status and completed arm-blocks.

## What it cannot tell you

- **The setting took effect.** TokenScope cannot verify that your command honoured the arm. Make the wrapper log it.
- **Cache effects.** Cache state differs across arms (cold vs warm); order balancing and `cooldown_s` reduce but do not
  remove it, and cost differences may partly be cache differences.
- **Cost attribution** is by time window (see [eval](eval.md)): run on an otherwise idle Hermes home.
- **Model drift.** Pin the model version for the whole experiment.
- **Causality, other task types, other models.** Few tasks give wide intervals; a non-inferior verdict at one margin
  is not proof of no quality loss.

## Worked example

`suite.json` has task `fix-parser` (`cmd`: `["python", "wrapper.py", "fix-parser"]`, `check`: your tests). `wrapper.py`:

```python
import os, subprocess, sys

arm = os.environ["TOKENSCOPE_ARM"]
ratio = os.environ.get("MY_WRAPPER_PRUNE", "0")
print(f"arm={arm} prune={ratio}", file=open("arm.log", "a"))   # proof the setting reached the run
# YOUR command: apply `ratio` however your setup supports it (config file, flag, proxy), then run the task
sys.exit(subprocess.call(["my-agent-task", sys.argv[1], "--prune", ratio]))  # placeholder, not a real tool
```

```
tokenscope compress-experiment plan prune-trial.json
tokenscope compress-experiment run prune-trial.json --confirm-spend
tokenscope compress-experiment report prune-trial
```
