# `tokenscope counterfactual`: what would another model have cost?

```
tokenscope counterfactual [--to MODEL ...] [--from MODEL] [--results FILE ...] [--since DAYS]
                          [--multipliers JSON] [--token-ratio LOW,HIGH] [--strata KEY] [--min-stratum 5]
                          [--quality-target 0.8] [--seed 0] [--resamples 2000] [--json] [--profile P ...] [--home DIR]
```

Takes the outcome-tagged tasks you already recorded (`tokenscope outcome record|run`, or `--results`) and, for each target
model, re-prices them offline and puts the quality evidence beside the cost. Read-only. Nothing is sent to any model.
Exit 3 on bad input (no outcome store, bad `--token-ratio`, `--resamples` above 100,000, names that are not plain identifiers, `--from` and `--to` naming the same model).

The output is an **ESTIMATE in weighted proxy units** (not money), reported as a bounded range, never a promise.

## What is computed

**Cost.** Every ledger row that belongs to a base task (same session join as `outcomes`, delegation followed across
profiles, each shared call counted once) is re-priced with the target's multiplier on its **recorded** tokens: uncached,
cache-read, cache-write and output shares are kept. A sensitivity band `--token-ratio LOW,HIGH` (default `0.75,1.25`)
scales the token volume, because another model may be wordier or terser. The band is an assumption, not a measurement.
Calls with unknown usage are left out and the cost is marked a lower bound. A recorded (base) model with no multiplier counts 1.0, as in `outcomes`; the number of such calls is printed as a WARNING and is `rows_with_assumed_multiplier` in the JSON. A target with **no configured multiplier has an unknown cost** (the block says so and shows no figure); it is never
priced at 1.0. Set multipliers in `limits.json` or pass `--multipliers '{"haiku": 0.2}'`.

**Quality.** Only what was observed. The target's pass rate is its pass rate on the tasks it actually ran (Wilson 95%),
next to the base tasks' own, and the difference gets a Newcombe 95% interval once both sides have 5+ tasks (with `--strata`: a bootstrap interval of the standardised rate, and the lower/upper bound used for `--quality-target` is that interval's). A target with
no recorded tasks has **unknown** quality: the report shows cost only and makes no cost-per-success claim.

**Cost per verified success** is the re-priced cost per task divided by the target's observed pass rate, with a range from
the cheapest cost and the highest plausible pass rate to the dearest cost and the lowest. The verdict is `cheaper`,
`more expensive`, or `inconclusive: the ranges overlap` when it is compared with the recorded cost per success interval.
It also prints a **break-even pass rate**: the rate the target must reach to cost no more per success than now.

`--quality-target 0.8` adds `meets` / `below` / `unclear` per target, judged on the lower or upper end of the evidence
range, and names the cheapest target that meets it.

## The confounds, and what `--strata` does about one of them

| Confound | Why it matters | Handled? |
|---|---|---|
| Task difficulty | People choose a model per task, so the target's tasks are not the base tasks | Partly: `--strata KEY` |
| Context drift | A different model reaches a different context size, cache state and turn count | No |
| Non-determinism | One recorded run per task is one draw | Shown as interval width |
| Token behaviour | The target may use more or fewer tokens | Band only |

`--strata type` (any outcome label key, see `tokenscope outcome record --label`) compares pass rates **within** each label
value and re-weights the target's rates to the base tasks' mix (direct standardisation). A stratum where the target has
fewer than `--min-stratum` tasks is dropped, with its base tasks, and the report says how many strata and tasks were used.
The cost figure still covers every base task while the standardised pass rate covers only the tasks in the strata used (the report prints both counts). It corrects only for the labelled part of difficulty. With no overlapping stratum the report says the adjustment is
unavailable and keeps the unadjusted rates. A paired experiment (`docs/counterfactual-design.md`) is still the stronger test.

## `--json`

`schema: tokenscope.counterfactual.v1`: `label`, `assumptions`, `confounds`, and one block per target with `cost`
(`per_task_low/per_task/per_task_high`, `change_vs_actual_pct`, `break_even_pass_rate`), `actual`, `quality`
(counts, rates, intervals, adjustment, verdict), `per_success`, `verdict`. Task ids, labels' values beyond the stratum
name, and any prompt or response text are never in the output.
