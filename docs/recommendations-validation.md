# `tokenscope optimise`: real-environment validation

Status: one environment validated (environment A, 2026-12-14). Environment B, an independent Hermes install, has not been run yet; the procedure is below. No experiment has been run, so **no improvement is claimed**.

## Environment A

| | |
| --- | --- |
| Agent | Hermes on a Claude Max subscription (weighted units are a usage proxy; no billing exists to compare) |
| Window | 7 days requested, 6.87 observed (ledger retention-limited), 2 gaps over 12 h with no calls (longest 16 h) |
| Volume | 12,162 calls, 15 profiles, 1.2B input tokens (94.3% cache reads), 15.1M output tokens |
| Coverage | 0 calls with unknown usage; cache accounting, tool results, delegation and failed calls all present |
| Outcomes | 3 recorded and joined tasks (needs 30 for any outcome-based claim) |
| Run | `tokenscope optimise` 3.7 s wall, 146 MB peak working set (see [performance](performance.md)) |

### Findings (8; top 5 shown by default)

| # | Rule | Status | Evidence | Size (share of window) | Verdict on review |
| --- | --- | --- | --- | --- | --- |
| 1 | R03 long sessions | investigate | observed | 135M weighted units in calls at or above the 120K hand-off threshold (50%) | **Useful, already known.** 105 sessions and 4,484 calls; the hub profile dominates. The owner already tracks "start a fresh chat" hygiene, so this confirms a known issue rather than revealing a new one. 96.5% of that input was cache reads, and the finding says so. |
| 2 | R04 context rewrite | investigate | inferred | 13.6M cache-write tokens (1.1% of input) | **Useful, new.** 146 rebuilds in 33 sessions, almost all in the hub profile. On those calls the prompt shrank by a median of 12%, but only 24% of the previous prompt was still read from cache. That points to history being rewritten mid-session (compaction or tool-output pruning), not to idle gaps. No earlier report showed this: `profile` only reports the 23 idle rebuilds. The mechanism is still inferred. |
| 3 | R06 delegation | observation | observed | 85M weighted units in child sessions (32%) | **Accurate, not actionable alone.** Correctly framed as overhead, not waste. No outcome data exists to compare delegation with a single agent. |
| 4 | R01 execute_code | observation | observed | up to 66M est. context exposure (5.6%) | **Partly redundant.** This is real volume, but it is mostly the same long sessions as #1; `overlaps_with` says so. |
| 5 | R01 read_file | observation | observed | up to 35M (2.9%) | Same as #4. |
| 6 | R04 idle | observation | observed | 2.4M cache-write tokens (0.2%) | **Correctly demoted.** This was `profile`'s "first fix" before. Here it ranks below the rewrite pattern, which is 6x larger. |
| – | R08 anomalies | – | – | 9 session alerts, all against a baseline median of 0 | **False positive, now suppressed.** The first run showed these. Alerts with a zero baseline are no longer reported (`zero_baseline_alerts_excluded`). |
| 7 | R02 repeated reads | observation | inferred | 125K est. tokens (<0.1%) | **Correctly minor.** 73 different-size re-reads (edits and slices) were excluded; 12 identical-size repeats remain. |
| 8 | R10 quality | collect_evidence | insufficient | 3 of 30 tasks | **Correct abstention.** |

The old `today` fallback would have said "route routine work to a cheaper model" from usage share alone. R05 did not fire: no model reaches the 50% share on this ledger's weights. Even if one did, it would ask for outcomes first.

### Answers to the validation questions

1. **Do the top findings identify genuine issues?** #1 does (a known issue), and #2 appears to (a new one, still inferred). Neither is proven waste.
2. **Are the actions practical?** Partly. #1 and #2 point to specific Hermes settings (`compression.threshold_tokens`, and how often compaction or pruning runs). #3–#5 are "investigate" or "compare" actions, which is honest but less immediately useful.
3. **Excessive duplication?** Yes, moderately. #1, #2, #4 and #5 are largely the same hub-profile sessions. They are marked as overlapping and never summed, but a reader still sees four views of one behaviour. See the improvements below.
4. **Missed inefficiencies?** Latency and semantic-cache redundancy were not assessed, by design (listed in `coverage.not_assessed`). Per-project attribution is not used.
5. **Useful without verified outcomes?** Yes for the diagnosis. It cannot say whether any change is an improvement, and it says so.
6. **Can a subscription user understand the benefit?** Sizes are given as weighted units and shares of the window, never as currency, and the text says "proxy, not billing". There is no figure for "how much of my Max allowance this is". Provider limits are not visible, so none is invented.
7. **Do results differ across environments?** Unknown until environment B is run. The synthetic demo home produces a different ranking (R01 read_file first), which only shows that the rules are not hard-wired to one ledger.

### Improvements this validation produced (already applied)

* **Large appends were counted as rebuilds.** R04 originally lumped 177 non-idle rebuilds into "unexplained". 25 of them had read at least 90% of the previous prompt from cache: these were large appends, not rebuilds. They are now excluded.
* **Context rewrites were mislabelled.** 146 of the remainder had a slightly smaller prompt and a broken prefix. They now form their own `context_rewrite` association; only 8 remain "unexplained".
* **R01 fired on volume alone.** Its volume trigger originally flagged `terminal`, whose outputs average about 400 tokens and are re-sent in long sessions. That restates R03. The rule now needs at least 10 results averaging 1K+ est. tokens, flags at most 2 tools, and marks volume-only findings as observations.
* **Overlap was too broad.** It originally meant "shares any session". It now needs at least half of the smaller finding's sessions to be shared.

### False positives and unresolved findings

* R08's 9 alerts were noise: every one was against a baseline median of 0, so they are now dropped. *Unresolved*: the anomaly engine itself still emits them for `tokenscope anomalies`.
* R01 exposure is an upper bound (`chars / 4` × later calls) and overstates cached re-reads.
* R03 uses the configured meter threshold (120K), not the model's real window. For a 1M-context model this may be normal operation.

## Controlled experiment plan for finding #2 (R04 context rewrite)

Nothing has been run. Running it spends Max quota and needs the owner's go-ahead.

| | |
| --- | --- |
| Question | Does less frequent compaction cut cache writes per verified task without lowering the pass rate? |
| Baseline | Current compaction settings of the affected profile |
| Treatment | One change only, e.g. a higher compaction threshold (or a larger pruning interval if that is the active mechanism; confirm with `tokenscope cachebust on` for one day first, which records digests only) |
| Workload | Representative tasks from the affected profile, each with a checkable result (tests pass, file produced), run in both arms in interleaved blocks (A, B, B, A). Size: at least 30 tasks per arm (`outcomes.min_reliable_n`). At that size the Wilson 95% half-width on a pass rate is about 15 points, so a tight margin cannot be shown; see acceptance |
| Outcome | `tokenscope outcome run --task … -- <check>` per task |
| Metrics | cache-write tokens and weighted units per verified success; pass rate (Wilson 95%) |
| Acceptance | Predeclared before running. Quality: the **lower bound** of the 95% CI for the pass-rate difference (treatment minus baseline) is above -15 points. With 30–40 paired tasks this is the tightest margin the data can support; showing -5 needs several hundred tasks. Efficiency: the 95% bootstrap CI of cache-write tokens per verified success lies entirely below the baseline's. A result passes only if both hold. Otherwise it is "not shown", not "worse" |
| Confounders | Task difficulty mix, Hermes or model upgrades between blocks, idle gaps (keep sessions active), cache state at block start |
| Commands | `tokenscope outcome run`, `tokenscope outcomes --group-by profile`, `tokenscope optimise --explain R04` before and after |

## Environment B: procedure

No access to the other owner's data or machine is needed or requested. On that machine:

```bash
pip install "git+https://github.com/bdaly3412/tokenscope@feat/optimise"   # or the release that ships optimise
tokenscope optimise --all                 # read it; nothing is changed or sent anywhere
tokenscope optimise --json > optimise.json
# Share only this anonymous summary, if you choose to:
python -c "import json;d=json.load(open('optimise.json'));print(d['coverage']['covered_days'],d['observed']['calls'],len(d['profiles']));[print(f['rule'],f['status'],f['evidence_level'],f['impact']['metric'],f['impact'].get('share_of_window_input') or f['impact'].get('share_of_window_weighted')) for f in d['findings']]"
```

For each finding, note: was it already known, new and plausible, or wrong? Was the action something you could do?
