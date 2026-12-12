# Budget gate and outcome join

Two read-only commands. They never call a model or a network, never change Hermes, and all cost numbers are
**weighted proxy units, not money** (see `diagnose.DEFAULT_WEIGHTS`).

## `tokenscope check`: budget gate for CI and cron

```text
tokenscope check [--max-5h N] [--max-day N] [--max-week N] [--max-context-pct N]
                 [--max-rebuilds-per-day N] [--max-waste-per-day N] [--strict] [--json]
                 [--context-max-age-hours H]
                 [--profile P ...] [--home DIR]
```

Budgets come from the flags and/or `<hermes home>/tokenscope/budgets.json`; **a flag wins over the file**, key by key.
tokenscope only reads the file. With no budget at all, an empty route object, or no rule to evaluate, the command exits 3.

```json
{"max_weighted_5h": 400000, "max_weighted_day": 1500000, "max_weighted_week": 6000000,
 "max_context_pct": 90, "max_cache_rebuilds_per_day": 5, "max_waste_tokens_per_day": 200000,
 "routes": {"anthropic": {"max_weighted_5h": 300000}}}
```

### Getting started: `tokenscope budgets suggest --write`

A fresh install has no `budgets.json`, so `check` exits 3. Let tokenscope propose one from your own history:

```text
tokenscope budgets suggest [--days N] [--percentile P] [--headroom F] [--profile P ...] [--home DIR]
                           [--json] [--write] [--force]
tokenscope budgets show [--profile P ...] [--home DIR] [--json]
```

For each rule with a per-period value (`weighted_5h`, `weighted_day`, `weighted_week`, `cache_rebuilds_per_day`,
`waste_tokens_per_day`) it observes that value over rolling periods ending now across the last `--days` (default 28),
using the same computation `check` uses, takes the `--percentile` (default 95, nearest rank), multiplies by
`--headroom` (default 1.2) and rounds up to 2 significant figures. Periods before the ledger's first row are not covered
and are excluded; periods whose usage is unknown are excluded and counted, never treated as 0. A rule with fewer than 7
covered periods (2 for the weekly rule), or whose percentile is 0, gets no suggestion and the reason is printed; a
budget of 0 is never suggested. `max_context_pct` (a current reading, not a per-period value) and per-route limits are
not suggested: add them by hand. Weighted units are a proxy, not billing. There is one `budgets.json` for the whole Hermes home:
a suggestion made with `--profile` is sized for those profiles, so run `check` with the same `--profile` (a plain
`check` sums every profile and can breach limits sized for one).

Without `--write` it only prints the per-rule explanation and the JSON. `--write` creates
`<hermes home>/tokenscope/budgets.json` (the only file it ever writes; exactly the schema above, no extra keys). It
exits 2 if the file exists unless `--force`, and 3 if no rule could be suggested. `budgets show` prints the file and
whether `check` would accept it (exit 3 when missing or invalid).

| Rule | Observed value |
| --- | --- |
| `weighted_5h` / `weighted_day` / `weighted_week` | weighted units in the rolling 5 h / 24 h / 7 d window (all routes; `routes` entries use one provider) |
| `context_pct` | context of the latest main call as a percent of the meter cap (`tokenscope alert --cap`); unknown when that call is older than `--context-max-age-hours` (default 24) |
| `cache_rebuilds_per_day` | calls in the last 24 h that wrote >= 30,000 cache tokens; unknown if any call that day has no `cache_write_tokens` (unless the known calls already breach) |
| `waste_tokens_per_day` | `waste` finding tokens for the last 24 h, heuristic findings excluded; findings can overlap, so read it as an upper bound |

Each rule is `ok` (observed <= limit), `breach` (observed > limit) or `unknown`, with `observed`, `limit` and a one-line
`reason`. Unknown means no data: no ledger rows in the last 7 days (or none for that route), no context reading,
`cache_write_tokens` not recorded, or no rows and no tool results to measure waste. Unknown is never treated as zero. A
quiet day with ledger rows older than 24 h is a real 0. A call's weighted units are known only when its input and output tokens are reported; a window containing only calls with unknown usage is unknown, and a mixed window is evaluated on the known calls with the count of left-out calls in `reason`. Waste from tool results needs `state.db`.

| Exit | Meaning |
| --- | --- |
| 0 | every rule ok (unknown rules are reported but do not fail, unless `--strict`) |
| 1 | at least one breach (wins over everything else) |
| 3 | config error: invalid `budgets.json` (bad JSON, wrong type, negative or non-finite number, unknown key, empty route object), bad flag value, no budgets, or no rule to evaluate. Details on stderr |
| 4 | nothing breached, some rule unknown, and `--strict` was given |

Argument-parser usage errors (an unknown flag) exit 2, as for every other command, so CI can tell a typo from missing data. `--json` prints
`{label, strict, exit_code, counts, rules: [{rule, route, status, observed, limit, reason}]}`.

## `tokenscope outcomes`: cost per verified success

```text
tokenscope outcomes [--results FILE ...] [--since DAYS] [--group-by model|profile|kind|label:KEY] [--format auto|jsonl|junit|promptfoo]
                    [--baseline FILE ...] [--seed 0] [--resamples 2000] [--json] [--profile P ...] [--home DIR]
```

Ingests pass/fail from a runner you already use (or, without `--results`, from the outcome store below) and joins it to the ledger. It does not run anything. Task ids must be
unique; `--format auto` picks by content.

| Format | Task | Join key |
| --- | --- | --- |
| JSONL, one object per line | `{"id": str, "passed": bool}` | `"session_id"`, or `"started_at"` + `"ended_at"` (ISO-8601, naive = local time, or epoch seconds) |
| JUnit XML | `classname.name` (just `name` without a classname) is the id; `failure`/`error` = failed; `skipped` ignored | `<property name="hermes_session_id" value=.../>` on the testcase, else `timestamp` + `time` attributes of the testcase |
| promptfoo JSON | `results.results[]` with boolean `success` (id from `id`, `description`, else `test-<testIdx>`) | `metadata.hermes_session_id`, or `vars.hermes_session_id` (also under `testCase`) |

XML is parsed with `xml.etree.ElementTree`. Any `DOCTYPE` or `ENTITY` declaration is rejected (text check plus an
expat-level handler), as is any declared encoding other than UTF-8 or ASCII.

**Join.** A task with a session id costs that session plus every delegated descendant (state.db parent links, across
profiles). A task with a time window costs every call whose start falls inside it (all profiles, or `--profile`;
`--profile` limits only window joins, a session join always follows delegation across profiles). A task that cannot be
tied (no key, session without ledger rows, empty window) is **unjoined**: counted and listed with a reason, never given
a cost. A call's weighted units are known only when its input and output tokens are reported. Calls without are left
out and never added as 0: a task with no known call is unjoined (`usage not reported`), and tasks with some are counted
in `partially_unknown`.

**Overlap.** Tasks that share calls (the same session twice, a task on a session and another on its delegated child, or
overlapping windows) are counted in `overlapping_tasks`. Each ledger call counts once in `total_weighted` and in weighted
per success, but each task's own cost (mean per task) includes the shared calls. A bootstrap over those per-task costs
would not describe the deduplicated total, so when any tasks overlap no interval is reported
(`weighted_per_success_ci95: null`, text `no interval: tasks share calls`).

**Report.** Tasks, passed, failed, unjoined; total and mean weighted units over joined tasks; **weighted per verified
success = total / successes**, which is `null` with text `undefined: 0 joined successes` when there are none (the same
holds for an interval); a 95% percentile bootstrap interval of that ratio (resample joined tasks with replacement,
`random.Random(seed)`, resamples where the ratio is undefined are skipped and counted, no interval with fewer than 2
joined tasks); a Wilson 95% interval for the pass rate over all tasks. Same inputs and seed give identical output.

**`--baseline`.** A second result set (joined against the same ledger). Over task ids joined in both it reports the
difference in weighted per success (current minus baseline; `no paired tasks` when no task id is joined in both) with a paired bootstrap interval (pairs resampled together).
It is an association, not proof: nothing else is held fixed.

Exit 0 on a report, 3 on unreadable or invalid input (stderr has the reason).

## Recording outcomes: `tokenscope outcome`

```text
tokenscope outcome record --id ID (--passed|--failed) [--score X] [--kind test|exit|review|user|eval]
                          [--label KEY=VALUE ...] [--session SID | --start T --end T] [--replace] [--home DIR]
tokenscope outcome run [--id ID] [--kind exit] [--session SID] [--label KEY=VALUE ...] [--home DIR] -- CMD [ARGS...]
```

These are the only commands that write, and only to `<hermes home>/tokenscope/outcomes.jsonl` (file created 0600 where the OS supports it; the directory is 0700 only if this command creates it, and it usually already exists from the observer). One JSON line per outcome: the JSONL task schema plus `score`, `kind`, `labels`, `recorded_at`.
`score` is a finite number in [0, 1]; `labels` are at most 16 identifier pairs (letters, digits, `_.:/@+-`; a repeated key is rejected). Identifier-shaped values only (ids, labels, session ids); they may still contain names, e-mail addresses or paths.
`kind=review` is a human or agent accept/reject of a change. Invalid input exits 3 with the reason on stderr; an id already in
the store exits 2 unless `--replace` (rewrites the store through a temp file and `os.replace`, keeping mode 0600). `outcome run` also takes `--replace` and checks the id **before** launching the command. Check and write happen under an advisory lock on `outcomes.jsonl.lock` (`msvcrt.locking` / `fcntl.flock`); after ~10 s without the lock the command exits 3 with the reason. A torn last line gets a newline before the next append; the reader skips lines that are not JSON at all and counts them as `unreadable_lines`, and `--replace` drops them. Each write re-reads the store under the lock, so it costs O(store size). If the store directory path is a file, that is exit 3 (not 'already recorded'). The reader keeps the **last** line per id and reports `duplicates_ignored` (a crash or an older tool may leave duplicates). The store and `--results` files are limited to 64 MiB and deeply nested JSON is an input error (exit 3).

`outcome run` runs CMD (argv list, **no shell**; CMD is resolved with `shutil.which` first; on Windows batch files (`.bat`/`.cmd`) would be parsed by cmd.exe, so they are refused with exit 3: use `outcome run -- cmd /c script.bat` explicitly), records passed = exit code 0 and the wall-clock window around
it, and returns the command's own exit code **verbatim**: 127 if not found on PATH, including an existing file that is not executable (recorded as failed), 126 if it cannot be started, 130 on Ctrl-C (recorded as failed), 128+N when a POSIX signal N kills it. Because of that, the child's own 2 or 3 cannot be told apart from tokenscope's; tokenscope's own pre-launch errors (exit 2 id exists, 3 invalid) print `tokenscope outcome:` on stderr. The default
id is `run-<UTC time>-<8 hex>`. A time-window join counts every ledger call that started in the window, **including unrelated
concurrent work**; pass `--session` when you know it. If the store write fails the command's exit code is still returned and a warning is printed.

`tokenscope outcomes` with no `--results` reads that store (exit 3 if missing or empty); `--since DAYS` keeps rows recorded in the
last DAYS days (store only); a `recorded_at` more than 300 s in the future is excluded and counted in `future_recorded_at`. The store is validated strictly (an invalid line is an input error naming it). JSONL `--results` files may carry the same optional `score`/`kind`/`labels`, but an invalid value there is left unset and counted in `ignored_fields` (`score`, `kind`, `labels`, `recorded_at`), so an existing runner's file keeps working. promptfoo `score` is used when numeric and within [0, 1]; otherwise it is left unset and counted in `score_out_of_range`
(promptfoo scores can exceed 1; they are not clamped). JUnit has no score.

## Quality-adjusted benchmarks

- `weighted_per_quality_point` = total weighted units of joined tasks **that have a score** / sum of their scores, with `scored_tasks`
  and a bootstrap interval (same machinery; withheld when tasks share calls). `null` with text `undefined: no scored tasks` or
  `undefined: scores sum to 0`. Unscored tasks are neither in the numerator nor the denominator.
- `small_sample: true` (and a printed WARNING) when fewer than `MIN_RELIABLE_N = 30` tasks joined. A rule of thumb, not a test:
  the numbers are still shown. Every cost ratio is printed beside its sample size.

## Grouping: `--group-by model|profile|kind|label:KEY`

Each group gets tasks, passed, joined / unjoined / unknown-usage counts, joined successes, pass rate with Wilson interval (over **all** the group's tasks), weighted per success and per quality
point with intervals, and `small_sample`. A task's model (or profile) is the one carrying the largest share of its known weighted
units; below a 0.8 share the task goes to `mixed`. For model/profile, tasks with no call joined go to `unjoined` and tasks joined only to calls with unknown usage go to `unknown usage` (counted, no cost).
For kind and label every task is grouped by its kind/label whether joined or not: pass rate covers all of them, cost metrics only the joined ones (each beside its n). A missing kind is `unspecified`, a missing label `(none)`. A call whose model is not recorded counts as model `unknown`. Unknown usage is never
summed as 0. **Cost per accepted change** = `--group-by kind`, the `review` group (its weighted per success, over its joined tasks; read it with the group's joined/unjoined counts).

## Limitations

- Weighted units are a proxy; no price, discount or savings figure is derived.
- Intervals describe your sample of tasks, not the runner or model in general; small samples give wide intervals.
- Time-window joins can mix in unrelated work running in the same window (including from `outcome run`); prefer session ids.
- Scores are as recorded; tokenscope does not judge them. Groups are small: read each group's sample size first. Model/profile grouping is by dominant share, so mixed tasks are not attributed.
- Pass/fail is taken as the runner reports it; tokenscope does not check the verifier.
