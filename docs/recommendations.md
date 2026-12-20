# Recommendations: `tokenscope optimise`

`tokenscope optimise` (alias `optimize`, Hermes: `hermes tokenscope optimise`) reads the same ledger, session metadata and tool results as the other reports. It answers one question: **what could you change about your agent setup, why, and how would you check that the change helped?**

The command is read-only. It makes no network or model calls and never changes configuration, routing or context settings. The commands it suggests are fixed strings, and it runs none of them. Weighted units are a proxy, not billing.

```bash
tokenscope optimise                     # top 5 findings, last 7 days, all profiles
tokenscope optimise --days 30 --all     # every finding; coverage shows what 30 days really means
tokenscope optimise --profile coder     # one profile (repeatable)
tokenscope optimise --explain R03       # full evidence, risks and verification plan (finding id or rule)
tokenscope optimise --json              # tokenscope.recommendations.v1, schemas/recommendations.json
tokenscope optimise --source all        # add Claude Code transcripts as a tool-result source
tokenscope optimise --project myrepo    # one project (directory base name); unattributable work is reported, never assigned
```

Example output on the synthetic demo home (`tokenscope demo --out demo --days 365 --seed 1`, then `tokenscope optimise --home demo`), cut to the first finding:

```text
TOKENSCOPE / OPTIMISE
Last 7 days · hermes · 3 profile(s)

Observed usage
  57.8M input tokens, 1.5M output tokens
  92.0% of input was cache reads
  1,109 recorded calls

Coverage
  7 of 7 requested days observed
  0 calls with unknown usage
  Verified outcomes: 14 joined task(s)
  6 gap(s) over 12h with no calls (longest 21.0h)

PRIORITY 1  [INVESTIGATE]  R01-5603fa
  read_file output is a large share of re-sent context
  Scope: tool read_file
  estimated context exposure tokens: up to 26.2M (45.3% of window)
  Evidence: observed
  Action: Narrow or paginate this tool's output (offsets, filters, result limits, targeted queries) before it enters context.
  Risk: A narrower result can omit information the task needed, causing extra calls
  Overlaps 6 other findings (same sessions; do not add)
  Inspect: tokenscope tools
```

## How it works

```text
ledger + state.db + tool results + outcomes + compression experiments   (read once: optimise.Snapshot)
        -> rules R01..R12 (pure functions of the snapshot; reuse attrib, profile, anomalies, outcomes, counterfactual)
        -> evidence and eligibility gates inside each rule (thresholds below; abstain when they are not met)
        -> overlap marking (shared sessions) and deterministic ranking
        -> tokenscope.recommendations.v1  ->  CLI text, --json, dashboard/desktop section, HTML report section
```

`tokenscope/optimise.py` is a single module. Each rule is a function `rule(snapshot) -> [finding]`, so it can be tested on its own with `Snapshot.of(rows=..., results=..., ...)` and no ledger. A rule that raises is reported in `rule_errors`, and the other rules still run. Future sources (Codex, OpenCode) add rows and tool results to the snapshot; the rules do not change.

## Categories

| Rule | Category | Fires when | Evidence | Reuses |
| --- | --- | --- | --- | --- |
| R01 | `tool_output` | a tool returned >= 3 results over 20K est. tokens, **or** (>= 10 results, mean >= 1K est. tokens, re-read exposure >= 2.5% of window input; at most 2 such tools) | observed (inferred when the "unreferenced" heuristic fired) | `attrib.tool_group`, tool-result loader |
| R02 | `repeated_reads` | >= 10 re-reads of a file in one session with **identical** size, no compaction boundary and no write/edit tool call in between (see [R02](#r02-repeated-reads-what-is-and-is-not-counted)) | inferred; `insufficient_evidence` (observation) when fewer than 10 are free of a command-running tool in between | `attrib.READ_TOOLS` |
| R03 | `context_growth` | a session with >= 10 main calls where, per call and against that call's own model capacity: `pressure_uncached` (>= 10 calls at >= 50% of capacity, >= 50% of their input uncached) or `growth_rewrites` (>= 25% of transitions break the cached prefix, >= 50% uncached input, last input >= 2x first and >= 2K tokens/call growth; works below any threshold). With unknown capacity: `configured_threshold_only` (>= 10 calls at/above `handoff_soon`, mostly uncached), labelled `inferred`. See [R03](#r03-model-aware-context) | observed (inferred when only the configured threshold fired) | `modelcaps`, `summary.limits` |
| R04 | `cache_rebuilds` | >= 10 rebuilds (>= 30K cache-write tokens) in one association: after an idle gap (> 5 min), or with no gap, no model switch and no context drop | observed (idle) / inferred (unexplained) | `profile._rebuilds` |
| R05 | `model_allocation` | one model >= 50% of weighted units | insufficient evidence below 30 joined outcomes; else counterfactual: simulated, or "keep" | `counterfactual.compare`, `outcomes.join` |
| R06 | `delegation` | >= 5 child sessions carrying >= 25% of weighted units | observed (overhead, not waste) | state.db `parent_session_id` |
| R07 | `failures` | >= 10 failed calls and >= 2% of main calls, or >= 5 failed verified tasks | observed | latency rows (`outcome != success`) |
| R08 | `anomalies` | the anomaly engine flags a day or session (`unexpected_deviation`, `repeated_deviation`, or genuinely large `new_activity`; zero/near-zero baselines are otherwise abstained from centrally, in `anomalies.py`) | observed | `anomalies.report` (modified z, 28-day baseline) |
| R09 | `budget_pressure` | a configured `limits.json` route budget >= 80% used in a rolling window | observed | `attrib.windows_report` (always the last 5 h / 7 days, whatever `--days` is) |
| R10 | `quality_adjusted` | below 30 joined outcomes: always, as "collect evidence"; otherwise when two profiles' bootstrap CIs of weighted-per-success do not overlap | insufficient evidence / inferred | `outcomes.grouped` |
| R11 | `semantic_cache` | **not in the fast report.** `cache-sim` scans request text and is not bounded enough for a default run; `coverage.not_assessed` says so | | `tokenscope cache-sim` |
| R12 | `context_compression` | a **completed** `compress-experiment` recommends an arm (non-inferior within its predeclared margin) | experimentally verified | `compressexp.report` (newest first, until 5 completed experiments are read) |
| R13 | `latency` | a comparable group (same source, model, prompt-size bucket and cache state) has >= 30 timed calls and its median time to first chunk is >= 50% of its median total duration | observed (never `investigate`) | `latency.classify`, the shared snapshot's latency rows |
| R14 | `project` | **`--project` only.** The project's attribution is reliable (>= 80% of the window's calls attributed, >= 30 calls, >= 2 comparable projects with >= 30 calls) and its cache-write share of input is >= 2x the comparables' median (and >= 5%, >= 50K tokens), or its mean tool result is >= 2x theirs (>= 1K est. tokens, >= 10 results each) | observed when attribution is `explicit`, inferred when `inferred` | `attrib.project_key` |
| R15 | `tool_candidates` | a **candidate** only: >= 10 identical-size broad search results (no write/edit between); or >= 3 results over 20K est. tokens of one tool each followed by a compaction boundary; or >= 5 web/fetch results over 8K est. tokens | inferred (never `investigate`) | tool-result loader |
| R16 | `workload` | outcomes joined to calls with known usage, grouped into strata (project x profile x model x kind x explicit labels); a stratum with >= 30 joined outcomes in each half (earlier vs later tasks by first ledger call) whose weighted units per verified success have non-overlapping bootstrap 95% intervals. Fewer than 30 per half: an `evidence_collection` finding saying how many of 30 exist. Never across strata | inferred at most (`experiment` tier when later is higher, `observation` when lower); `insufficient_evidence` when collecting | outcome store joined to the ledger, `state.db` project |

R11 is deliberately deferred: running it would make the default command slow and depend on prompt text. `tokenscope latency` has the full per-model percentiles; R13 only reports where the time of comparable calls goes.

### R16: workload-normalised efficiency

R16 asks whether resource use per verified success changed **inside one comparable workload**, never between unlike work. A stratum is the explicit combination project (from `state.db`, explicit or inferred; no project = excluded) x profile x model (each the dominant one of the task's calls, `outcomes.MIXED_SHARE`) x outcome `kind` x the task's explicit labels (identifiers only). Task difficulty is never inferred: prompts are not read or stored, so give hard and easy work different labels (`tokenscope outcome record --label difficulty=hard`) and they become different strata. A coding profile is never compared with a research profile because profile is part of the key.

Within a stratum the tasks are ordered by their first ledger call and split in half. Each half needs `outcomes.min_reliable_n` (30) joined outcomes; below that R16 emits one `evidence_collection` finding that lists the largest strata and exactly what is missing (for example `18 of 30 joined outcomes in the earlier period, 12 of 30 in the later`) and makes no performance claim. With enough outcomes it reports each period's weighted units per verified success (failures included, so failed work raises the figure), cache-write tokens per outcome, tool calls per success (only when tool results are loaded) and wall time per success (the calls' recorded span, idle time included), each with n. Only weighted units per verified success decides: a finding needs non-overlapping bootstrap 95% intervals; the other metrics are descriptive, so one gap is not tested several times. Intervals are withheld, and R16 abstains, when tasks share calls.

Excluded and counted in `observation.excluded`: tasks with unknown usage (never zero), tasks with a partly unknown call (cost would be a lower bound), tasks not joined to any call, tasks split between profiles or models, and tasks with no recorded project. The finding is an association over time (`possible_cause` is "not identified"); a model or agent change, a toolset change or an unlabelled difficulty shift are equally consistent with it.

### Tool exposure: what is and is not known

R01 (and R15) report **upper-bound context exposure**: result chars/4 x later assistant turns. It is not savings and not provider token accounting. Where the ledger has the later calls of the same session, `observation.exposure_split` apportions that exposure by each later call's recorded cache fields into `cache_read_tokens`, `cache_write_tokens` and `uncached_tokens`, assuming the result is spread evenly through the prompt (an apportionment, not a measurement). Whatever cannot be joined is `unattributed_tokens`: no ledger session (a Claude Code subagent), fewer ledger calls than transcript turns, or cache fields not reported. `observation.compaction` counts results followed by a compaction boundary (exposure stops there) against results with none seen (exposure runs to the session end: an upper bound). `observation.attribution_impossible` lists what is never known: which later calls used the result, and whether the same information was fetched again.

### R02: repeated reads, what is and is not counted

For each pair of consecutive reads of one path in one session:

| Between the reads | Counted as |
| --- | --- |
| a compaction boundary | excluded: a legitimate re-read (`possibly_across_compaction_excluded`) |
| a write/edit tool call (`Edit`, `Write`, `write_file`, `patch`, ...) in the session | excluded (`after_write_or_edit_tool_excluded`). The edit's target file is not recorded, so any such call counts |
| a different size | excluded (`different_size_repeats_excluded`): a different range **or** a changed file; the two are indistinguishable |
| unknown order (no timestamp) | excluded (`order_unknown_excluded`) |
| identical size | candidate. `identical_size_no_command_between` counts the ones with no command-running tool between; `identical_size_after_shell_command` the rest (the command may have edited the file) |

Identical size never proves identical content, and a repeated path is never called waste by itself. The finding is `inferred` with at least 10 candidates free of a command in between, otherwise `insufficient_evidence` and an observation. Repeated broad searches (`repeated_discovery_same_size`) are counted the same way; search arguments are not recorded, so same size does not prove the same query. They are surfaced only as R15 candidates.

### R13: latency, and per-source availability

Each source reports what timing it has in `capabilities.<source>` (computed per window, never assumed):

| Level | Hermes | Claude Code (ingested) | SDK / OTLP |
| --- | --- | --- | --- |
| `request_timing`, `pre_generation_delay` (time to first chunk) | `available` for calls with a `request_timing` row (0.6+), else `partial`/`unavailable` | `unavailable`: transcripts hold message timestamps, no request start or end | `unavailable` unless rows carry timing |
| `decode_throughput` (output tokens/s over first chunk to end) | needs the decode interval (>= 0.2 s) **and** output tokens | `unavailable` | same |
| `total_duration` | where `ended_at` is recorded | `unavailable` | where recorded |
| `tool_time` | `unavailable` | `unavailable` | `unavailable` (no source records when a tool started or finished) |

Rules: time to first chunk (pre-generation delay), total duration and tool time are separate quantities and never merged. Output tokens/s is the decode rate only when the decode interval and token counts exist for >= 30 calls of the group; otherwise the group reports `basis: broader_total_duration_proxy` (tokens over total duration, which includes the wait and so understates decode speed). Retried calls are left out. Groups below 30 calls, and groups where decoding dominates, produce nothing. R13 never says another model or provider would be faster: it compares only a model's own calls, by prompt size and cache state.

### Project scope (`--project`)

`tokenscope optimise --project NAME` runs every rule on one project's sessions (reusing the already loaded snapshot) and adds R14. NAME is a directory base name as `tokenscope projects` lists it; paths are rejected and never printed. The document gains a `project` block:

- `attribution_sessions`: sessions by `explicit` (state.db recorded a git repository root), `inferred` (only the working directory's base name) or `unavailable`;
- `unallocated`: calls whose project is unknown (Claude Code and SDK sources have no state.db session, sessions missing from state.db, the home folder). They are counted and shown, never assigned to the requested project or any other;
- `status`: `ok`, `not_found` (exit 2 in text mode), or `attribution_unavailable` (no session of the window could be attributed; no rule runs).

Each project finding carries `scope.project` and `scope.project_attribution`; its id differs from the same rule over all work. R14 abstains below 80% attributed calls and without comparable projects.


### R03: model-aware context

Capacity comes only from (1) `limits.json` `"context_windows": {"<exact model name>": tokens}` (`explicit`, wins) and (2) Hermes' `context_length_cache.yaml` (`recorded`; one field, no credentials; a model with conflicting values is unknown). Matching is exact; no prefix or family guessing. Otherwise `unknown`. Capacity is resolved per call, so model switches and mixed-capacity sessions are judged call by call; a cache break at a model switch is R04's, not a rewrite.

Separate metrics, none alone a verdict: absolute input tokens; pressure (input / capacity, only when known); the configured `handoff_soon` threshold; uncached input (input minus cache read); cache read and write; growth per call; rebuild and drop frequency. A large, stable, heavily cached context does not fire, and no finding recommends compaction because of a token count. Each finding names the firing metric in `observation.triggers` and each top session's `triggers`; `capacity_sources` counts explicit/recorded/unknown sessions. Fields are additive within `tokenscope.recommendations.v1`.

### Why the old summary fallback changed

`today`/`week` used to say "*model* is N% of weighted use: route routine work to a cheaper model" whenever one model passed 50%. Usage share says nothing about whether another model would do the same work as well. The line now reads "usage share alone does not justify a model change (record outcomes, then run `tokenscope optimise`)". R05 suggests a model experiment only when 30 or more verified outcomes exist and the counterfactual shows a bounded cheaper option. Even then it says *experiment first*, never *switch*. Everything else in `today`/`week` is unchanged: they do not run the full engine, which keeps them fast.

## Evidence levels

| Level | Meaning | Example |
| --- | --- | --- |
| `experimentally_verified` | A completed paired experiment passed a predeclared non-inferiority margin on its own task suite | R12 |
| `observed` | A directly measured condition. Says nothing about whether it was unnecessary | 12 sessions ran >= 10 calls above 120K tokens |
| `inferred` | A pattern with other possible explanations | identical-size re-reads; cache rebuilds with no visible cause |
| `simulated` | An offline model of a hypothetical change | counterfactual re-pricing |
| `insufficient_evidence` | No meaningful conclusion; the action is to collect evidence | 3 joined outcomes, need 30 |

There are no confidence percentages. Evidence level and size are separate fields.

## Ranking

Findings and problems are sorted by a fixed lexicographic key, not a score. Each dimension only orders items that tie on every earlier one:

1. **Evidence level**, strongest first (`experimentally_verified` → `observed` → `inferred` → `simulated` → `insufficient_evidence`).
2. **Impact basis**: observed before experimental, estimated, simulated and upper-bound. A 100M-token upper bound never outranks a smaller, reliably observed problem.
3. **Actionability** (`kind`): `actionable`, `verified_improvement`, `investigation`, `observation`, `evidence_collection`.
4. **Scope and recurrence**: more affected sessions first.
5. **Intervention risk**, declared per rule: `low` before `medium` before `high`. Observations and evidence collection are `low`.
6. **Outcome evidence**: findings backed by verified outcomes or a completed experiment first.
7. **Overlap demotion**: a finding that only supports another finding's problem ranks after it.
8. Then, as a late tie-break, the share of the finding's own window total (shares of different totals are not one scale), rule and id for determinism.

`kind` is mapped from `status` (`investigate`=`actionable`, `experiment`=`investigation`, `observation`, `collect_evidence`=`evidence_collection`, `verified`=`verified_improvement`); `status` is kept for compatibility.

## Problems: grouped findings

The text view shows **problems** (top 5; `--top N`). `--all` lists every individual finding; `--explain <id>` takes a finding id, a group id (`G-xxxxxx`) or a unique rule.

A finding joins the group of the highest-ranked primary it relates to most strongly. Relations are measured only through shared sessions (at least half of the smaller finding's sessions), so findings that merely sit in the same profile, or share fewer sessions, stay independent. Each member carries a relation to its primary:

| relation | meaning |
| --- | --- |
| `confirmed_common_mechanism` | a rule-declared relationship **and** supporting data. Today only R03 (a non-weak trigger fired) + R04 `context_rewrite` in the same sessions. |
| `likely_associated` | declared as plausibly related (R01/R02/R03 and R03/R04 pairs), data supports the overlap, mechanism not shown |
| `shared_observation` | the same sessions, no declared relationship: overlap alone never implies a cause |
| `independent` | nothing shared; the finding is alone in its group |

Each group answers: what was observed (the primary's metrics), why it matters, evidence level (never stronger than the weakest of the primary and its `confirmed`/`likely` members), possible mechanism (`mechanism_status`: `confirmed`, `hypothesis` or `unidentified`), alternative explanations, suggested intervention, risks and a verification plan. The group's impact is its primary's alone and `additive` stays `false`; nothing is summed.

The text view shows 5 problems. The dashboard and report still show the top 5 findings.

## Overlaps: never add the sizes

Large tool results, repeated reads, long sessions and cache rebuilds often describe **the same calls**. Every impact has `additive: false`. `overlaps_with` lists other findings that share at least half of the smaller finding's sessions. No total is computed anywhere. An exposure of "up to 26M tokens" is the size of the context those results occupied on later calls. It is not what removing them would save. Most of it was cache reads, which weighted units already discount.

## Coverage and retention

`coverage` records:

- the requested window and the observed one (`covered_days` starts at the ledger's earliest row);
- `retention_limited`;
- calls with unknown usage, and calls with no cache fields;
- failed calls recorded;
- gaps over 12 hours with no calls. An idle user and an inactive observer look the same, so a gap is not proof of either.

The observer keeps 7 days by default (`TOKENSCOPE_RETENTION_SECONDS`). `--days 30` on a 7-day ledger is reported as about 7 covered days, not 30, and the anomaly baseline is only scored where days are covered.

## Source capabilities

`capabilities` is computed from the data in the window, not from a static table:

| Capability | Hermes | Claude Code (ingested) | Codex / OpenCode (ingested) | SDK / OTLP |
| --- | --- | --- | --- | --- |
| Token usage | per call | per response | per response / per assistant message | per event, if sent |
| Cache accounting | route-dependent (`partial` when some routes omit it) | where the transcript records it | where the session records it | if sent |
| Tool attribution | state.db tool results | transcripts (`--source claude-code` / `all`, the default) | unavailable | unavailable |
| Delegation | state.db parent sessions | unavailable | unavailable | unavailable |
| Failed calls | observer hook (`api_request_error`) | unavailable | unavailable | unavailable |
| Verified outcomes | only when recorded (`tokenscope outcome`, `eval`) | same | same | same |
| Provider billing | not established | not established | not established | not established |

Each ingested agent is its own key (`claude-code`, `codex`, `opencode`); any other agent writing through the SDK or OTLP is `sdk`. Tool-result shares (R01, R02, R15) are divided by `coverage.tool_result_input_tokens`, the input of the sources whose tool results were read, so a large Codex or OpenCode window cannot dilute them.

"Unavailable" means this run found none. Rules that need a missing capability return nothing: for example, R06 needs `parent` metadata and R07 needs failed calls. They never infer a value.

## Verification and experiments

Each finding carries a `verification` block: a suggested comparison or inspection, never run by TokenScope. Every block has these fields (the legacy `workload`, `outcome_measure`, `success_metric`, `quality_requirement`, `commands` stay):

- `baseline` and `suggested_change`;
- `comparable_workload` (the same task suite for both arms) and `outcome_measurement` (pass/fail recorded by `tokenscope outcome run` or `eval`, never model output);
- `resource_metrics` to compare (weighted units per verified success, cache-write tokens, rule-specific counts);
- `minimum_observation` (usually >= 30 joined verified outcomes per arm);
- `confounders`;
- `acceptance_criteria` and `revert_if`;
- `commands` and `command_plan`: each command with `requires_owner_approval`. A command that runs a suite or a user command (`eval run`, `compress-experiment run`, `outcome run`) or changes an opt-in setting (`cachebust on|off`) is `requires_owner_approval: true` with an `approval_reason`: it may spend inference quota and must never be run automatically. `<placeholder>` tokens are values to fill in. Every command is checked against the real CLI parser in the tests (subcommand and flags exist, no shell metacharacters, so the same text works in PowerShell, cmd and POSIX shells).

`automatic` is always `false`. The engine never starts an experiment; `compress-experiment run` needs `--confirm-spend`. Historical outcomes on different tasks never count as verification, and neither does a routing gate passing for a target model.

## Statistics and limits

- Outcome-based rules need `outcomes.min_reliable_n` (30) joined tasks. Intervals come from `outcomes` (bootstrap 95% CI, Wilson for pass rates) and are not recomputed here.
- R10 compares several profiles. One non-overlapping pair can appear by chance, and the finding says so. Profiles do different work, so it is reported as an *experiment*, not a conclusion.
- `chars / 4` token estimates are labelled `estimate` or `upper_bound`; they are not provider token accounting.
- Cache rebuilds after idle gaps are an *association*. The provider does not report cache expiry, so a cause is never stated. When a call reads at least 90% of the previous prompt from cache, the large write is a big append, not a rebuild, and is not counted.
- Without workload or outcome data, an anomaly can be more successful work. The finding says that.
- Anomaly states (`anomalies.py`, shared by `tokenscope anomalies`, the dashboard and R08): `insufficient_baseline`, `new_activity`, `expected_variability`, `unexpected_deviation`, `repeated_deviation`. A zero or near-zero baseline median (under 10% of the per-metric floor) is never scored; the value is `new_activity` only if it reaches the floor (weighted units 5,000; calls 10; peak prompt 20,000; rebuild rate 0.2) and exceeds 1.5x the largest other baseline value, otherwise it abstains. Against a real baseline a high flag also needs a rise of at least 25% of the floor and 50% of the median. R08 reports `observation.new_activity_alerts` (replaces `zero_baseline_alerts_excluded`).

## JSON

Schema: [`schemas/recommendations.json`](../schemas/recommendations.json) (`tokenscope.recommendations.v1`, JSON Schema 2020-12).

- Top level: `schema`, `label`, `generated_at`, `window_days`, `source`, `profiles`, `observed`, `coverage`, `capabilities`, `findings`, `conclusion`, `rule_errors`, `notes`. Additive in v1: `groups[]` (see above; `findings[]` is unchanged and complete); with `--project` also `project`.
- New optional `capabilities.<source>` strings: `request_timing`, `pre_generation_delay`, `decode_throughput`, `total_duration`, `tool_time`. New categories: `latency`, `project`, `tool_candidates`.
- `conclusion`: one of `recommendations`, `observations_only`, `no_supported_recommendation` or `no_data`.
- Each finding: `id` (`R03-bfbbcd`; stable for the same rule and subject), `rule`, `priority`, `category`, `title`, `status`, `evidence_level`, `scope`, `observation`, `impact`, `recommendation`, `verification`, `limitations`, `inspect`, `overlaps_with`. Additive: `kind`, `possible_cause`, `alternative_explanations`, `intervention_risk`, `group`, `group_relation`.
- `impact` holds `{metric, value, qualifier, basis, additive:false}`. Additive: `impact.pressure` (see Subscription wording), top-level `usage_context`, and `configuration` on findings and groups (see Configuration-aware advice).
- Unknown values are `null`. Non-finite numbers raise an error instead of being written.

New optional fields can be added within v1. Removing or renaming a field needs `v2`.

The dashboard route `GET /api/plugins/tokenscope/optimise?days=7` returns a pre-formatted subset with the top 5 findings; the page performs no calculation. The existing `/recommendations` route and its contract are unchanged.

## Subscription wording

Many users pay a flat subscription (for example Claude Max), not per token. Dollar figures mean nothing to them, and TokenScope cannot see their plan, quota or remaining capacity. So the engine says what it can observe, in their own terms, and says plainly what it cannot:

- **Not observable, stated explicitly.** Every text report and `usage_context.note` says: subscription plan, quota and remaining capacity are not visible; every share is a share of your own observed usage; weighted units are a proxy, not billing. `usage_context.subscription_quota` is always `not_observable`.
- **Workload, not money** (`usage_context`, shown as "Workload (your own observed usage)"): weighted units, weighted units per active day, the change against *your own* earlier active days (needs 3+ active days in the 28 days before the window, otherwise it says there is no baseline yet), concentration (largest session; largest project, with the attributed share, so unattributed work is visible) and weighted units per verified success (only with 30+ joined tasks).
- **Pressure breakdown** (`impact.pressure` on each finding that names sessions): the cache-write share of input, the uncached-input share, the cache-read share, the output share of tokens and the top-session share, all of *that finding's own sessions* and from data already in the snapshot. A route that does not report a cache field leaves that share `null`; unknown is never zero. This describes what the calls are made of (cache writes, uncached input and output are the demand a subscription feels), not how close you are to a limit.
- **Never claimed:** exact money saved, exact remaining capacity, a percentage of an account limit, or any guaranteed effect on rate limiting. Simulated and estimated figures stay labelled (`simulated`, `estimate`, `upper_bound`) and a weighted metric is printed with "proxy, not billing".
- A test (`test_wording_guard_over_every_rule_group_and_text_view`) scans every string emitted by every rule, group and text view for banned claims (`save $`, `you will save`, `guaranteed`, `free up your quota`, `remaining quota`, a percentage of an account/plan/quota, `$<amount>`) and requires that any "estimated reduction/saving" wording carries the "proxy, not billing" or "observed weighted" framing.

## Configuration-aware advice

Some findings can point at a real Hermes setting. `tokenscope/hermesconfig.py` reads a **fixed allowlist** of keys from each affected profile's `config.yaml` and nothing else. A finding names a setting only if the key is in that allowlist; it then states the observed value per profile, the proposed trial, the negative consequences, how to verify and how to roll back. Nothing is applied: `tokenscope` never edits Hermes configuration, it prints commands for you to run.

Verified against **Hermes 1.0.4** (`hermes --version`; installed copy: `hermes_cli/config_defaults.py` `DEFAULT_CONFIG`, `apps/docs/content/en/user-guide/configuration.mdx` and the pages named below):

| Key | Used by | Evidence |
| --- | --- | --- |
| `compression.threshold` (ratio, default 0.5) | R04 `context_rewrite` | `config_defaults.py` (`compression.threshold` and its comment on the 0.75 small-window floor); `configuration.mdx` (`compression:` block, threshold 0.50) |
| `compression.threshold_tokens` (tokens or null) | R03 | `config_defaults.py`; `configuration.mdx` (absolute cap, the lower of cap and ratio applies) |
| `compression.proactive_prune_tokens` (tokens, 0 = off) | R04 `context_rewrite` | `config_defaults.py`; `configuration.mdx` ("each committed prune rewrites already-sent history and breaks the prompt cache") |
| `compression.micro_compact` (bool) | R04 `context_rewrite` | `config_defaults.py` (its comment: every pass rewrites sent history and breaks the prompt-cache prefix; points to `developer-guide/micro-compaction.md`, not read in full) |
| `delegation.max_spawn_depth` (count, default 1) | R06 | `config_defaults.py` ("each level multiplies cost") |
| `model.default` (name; legacy `model: <name>` also read) | R05 experiment | `config_defaults.py`; `integrations/providers.md`; `hermes_cli/config.py` |

Rules for a finding that carries a `configuration` entry (additive field on findings and on the group's primary):

- **Precise** (`mode: precise`) only when the installed Hermes version (read from `<home>/hermes-agent/install-stamp.json` `baseVersion`) equals the verified version **and** every affected profile's value was read. The entry lists `observed` per profile (`set`, `default`, `invalid` or `unknown`), `intervention`, `consequences`, `verification` and `rollback`.
- **Conditional** (`mode: conditional`) when the version is different or unknown, or the file is missing, unreadable, malformed, oversized or the value is not a valid scalar. The text is then "Check whether your Hermes version exposes `<key>` ...", no value is proposed and there is nothing to roll back.
- A key appears only for the profiles where it is the lever: a setting that is already off (for example `proactive_prune_tokens: 0`) is not recommended. Each profile has its own `config.yaml` (`<home>/config.yaml` for `default`, `<home>/profiles/<name>/config.yaml` otherwise); one profile's value never stands for another's. Claude Code and SDK agents have no Hermes configuration, so they get no entry.
- **Rollback**: `hermes [-p <profile>] config set <key> <previous value>`, or `hermes [-p <profile>] config unset <key>` when the key was not set. `hermes config set` refuses unknown keys under a known section (without `--force`), a second guard against invented keys. Record the observed value before changing anything.
- Hermes picks up `compression.*` and `model.context_length` edits on the next message of a running gateway (`configuration.mdx`), so a trial takes effect without a restart; roll back the same way.

Privacy of the reader: it opens only `config.yaml` (of the profile in question) and `install-stamp.json`, reading at most 256 KiB; it never opens `.env`, `auth.json` or any other file; every line that is not an allowlisted key is discarded while scanning and is never stored, returned or logged, so `api_key`, token, `base_url`, provider and auth sections cannot appear in any output. Values are type-checked (ratio, token count, flag, a plain model name); anything else is `invalid` and not echoed. The parser is a minimal YAML subset (block mappings and scalars); a file it cannot read with certainty is reported as unreadable, never guessed. Commands in `rollback` are built from the profile name (`[a-z0-9_-]`), an allowlisted key and a type-checked value only.

Not in the allowlist, on purpose: `toolsets` (documented, but no rule can yet justify a change), `compression.enabled`, `delegation.model`, `delegation.max_concurrent_children`, anything credential- or endpoint-related.

## Privacy and security

- Read-only SQLite access, no writes, no network, no model calls, no subprocesses (a test fails if `subprocess` is called).
- Tool, profile, model, error and file names are untrusted. `optimise.clean` replaces control, bidi and line-separator characters and caps length for terminal and JSON output. The HTML report escapes every cell, and the dashboard renders text nodes only.
- Scope never contains paths or raw session ids. Sessions appear as 8-character sha256 prefixes and files as base names only (R02 `worst_file`).
- Suggested commands are constants in the code, never built from log text. The only built commands are the configuration `rollback` strings (see Configuration-aware advice): a validated profile name, an allowlisted key and a type-checked value.

## Troubleshooting

| Message | Meaning |
| --- | --- |
| `No calls recorded in this window` | Empty or missing ledger for these profiles; check `tokenscope status` or pass `--home`. |
| `No sufficiently supported optimisation recommendation is available` | Data exists, but nothing passed a rule's evidence gate. This is a valid result. |
| `No change is recommended yet` | Only observations or evidence-collection items. |
| `Rules that failed: R08 (…)` | One rule hit unexpected data; the others ran. Please report it with `--json` output. |
| `(retention-limited)` | The window is longer than the ledger. |

Real-environment results: [recommendations-validation.md](recommendations-validation.md).
