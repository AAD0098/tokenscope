# `tokenscope route simulate`: replay recorded traffic through a routing policy

```
tokenscope route simulate POLICY.json [--days 14] [--multipliers JSON] [--token-ratio LOW,HIGH] [--no-switch-penalty]
                                      [--results FILE ...] [--since DAYS] [--quality-target 0.8] [--json]
                                      [--profile P ...] [--home DIR]
```

An offline simulation. Nothing is routed, no model is called, no setting changes, and the policy file is only read
(1 MiB cap, strict schema). There is no live routing in TokenScope; if one is ever added it will be a separate opt-in component.
Exit 3 on a bad policy (invalid JSON, duplicate keys, `NaN`), a routed model with no multiplier, or unreadable ledger or outcome data.

## Policy

```json
{
  "name": "aux-to-haiku",
  "rules": [
    {"id": "titles", "when": {"kind": "auxiliary", "aux_task": ["title", "compression"]}, "route_to": "haiku"},
    {"id": "short-main", "when": {"kind": "main", "input_tokens_lt": 4000, "call_index_lt": 3}, "route_to": "sonnet"}
  ],
  "default": null
}
```

Rules are tried in order; the first whose `when` matches wins, else `default`, else the call stays as recorded.
`route_to` is a model name; it must have a multiplier (`limits.json` or `--multipliers`), otherwise the simulation refuses
to run rather than price it at 1.0.

Conditions (all must hold): `kind` (`main`/`auxiliary`), `aux_task`, `profile`, `model` (substring of the recorded model),
`input_tokens_lt` / `input_tokens_gte` (prompt size), `call_index_lt` / `call_index_gte` (main calls only: position in the
recorded session, counted from its first call even when `--days` excludes it).

**Hindsight is refused.** A router knows these only before it sends: kind, task, profile, model, prompt size, position.
Output size, duration, errors, finish reason, outcome, cost and the like are known only afterwards, so a policy naming them
is rejected with a message. Otherwise the simulation could look better than any real router could be.

## Cost model

Each moved call is priced at the target's multiplier on its **recorded** tokens, inside the `--token-ratio` band
(default `0.75,1.25`, an assumption). A call on a model the session was not on just before cannot read that model's
prompt cache, so its cache reads are charged as cache writes: the **switch penalty**, on by default. It applies when a call
moves to another model, when a session's first call is moved, when a call that stays on its recorded model follows a moved
call (counted separately as `unmoved_calls_on_a_cold_cache`), and to every moved auxiliary call. It ignores a cache that is
still warm from earlier traffic on the new model (pessimistic). A model change that is already in the recording, with no moved call on either side, is not charged. A prompt size the ledger did not record matches no size rule. `--no-switch-penalty` turns it off. Calls with unknown
usage are left out of the prices and counted, never priced at 0; they are still routed, because whether usage was recorded
is not known before a call. A recorded model with no multiplier counts 1.0 in the actual cost, as elsewhere in tokenscope;
all such priced calls are `actual_assumed_multiplier_calls`, and the moved ones (where the saving is uncertain) `moved_calls_with_assumed_baseline`, which also prints as a WARNING.

## Quality is not simulated

The report ends with what recorded outcomes say about each routed-to model (tasks it dominated, pass rate with a Wilson 95%
interval). Those are **different tasks** from the calls you moved. The `quality gate` line reads `VERIFIED` only when
`--quality-target` is set and every routed-to model's evidence lower bound reaches it; otherwise `NOT VERIFIED` and the
savings are not a result. Cheap-looking numbers with a missing quality measure are the failure this tool is built against.
To test a policy for real, run a paired experiment (`docs/counterfactual-design.md`) or the eval harness (`docs/eval.md`).

`--json`: `schema: tokenscope.route.v1` with totals (`actual_units`, `simulated_units` as low/point/high, `change_pct`),
per-rule moves, routed model counts, `quality` and `switch_penalty_units`.

## route recommend

```
tokenscope route recommend --quality-target P [--to MODEL ...] [--days 14] [--holdout-days N] [--max-candidates 200]
                           [--top 10] [--write FILE] [--force] [--json] [--multipliers JSON] [--token-ratio LOW,HIGH]
                           [--no-switch-penalty] [--results FILE ...] [--since DAYS] [--profile P ...] [--home DIR]
```

Searches for a policy that lowers simulated cost while the recorded quality of every target model clears `--quality-target`
(required: there is no recommendation without a quality bar). It is a search over `route simulate`: every evaluation calls
the simulator, so pricing, the switch penalty and the quality gate are exactly the ones above. Nothing is routed or applied;
the only file written is the one you name with `--write`.

- **Targets**: `--to`, else every model with a configured multiplier lower than the highest recorded-model multiplier in the
  window. Targets are multiplier keys (model substrings), matched against model names exactly as in `simulate`. A target with
  no multiplier is refused, and so is any non-finite or negative merged multiplier (exit 3).
- **Candidates** (pre-call features only, the same `when` keys as `simulate`, never a hindsight key): each auxiliary task, all
  auxiliary calls, main calls with `input_tokens_lt` at the 25th/50th/75th percentile of recorded main prompt sizes, main calls
  with `call_index_lt` 1, 2, 3 or 5, and each profile; each to each target. Deduplicated, deterministic order; the cap (`--max-candidates`, default 200, at most 1000, else exit 3) cuts by feature and interleaves
  the targets, so no target is starved by name order, and a truncation is reported in `reasons`. Only the window's calls plus
  earlier calls of their sessions are simulated (what `call_index` and the switch penalty need).
- **Admissibility**: a target is admissible only if `simulate`'s quality gate would read VERIFIED for it, i.e. its recorded
  outcomes' Wilson lower bound is >= P. Inadmissible targets are listed with their task count and lower bound.
- **Search**: every single-rule policy is simulated; then greedy composition starts from the best rule and repeatedly appends
  the rule (first match wins, so order = order added) that lowers point units most, stopping when nothing gains >= 1% of actual
  units or after 10 rules (each round tries at most the 50 best single rules). Deterministic. With no priced actual units
  there is no candidate.
- **Robustness**: `recommended` only if the HIGH end of the token-ratio band, with the switch penalty on, is below actual
  units. Otherwise the output says `no robust saving` and shows the best candidate as `NOT RECOMMENDED`. With `--holdout-days`
  the holdout figure must also pass this test. `--no-switch-penalty` changes the reported figures and the search, never this
  decision.
- **Holdout**: thresholds are chosen on the same data they are scored on, so without `--holdout-days` the result is labelled
  IN-SAMPLE. With `--holdout-days N` the policy is chosen on the window before the last N days and its simulation on the last N days
  (OUT-OF-SAMPLE) is reported next to the in-sample figure; exit 3 if either side has no calls. N must be smaller than `--days`.
  Outcomes are split by the ledger calls they join to (their session, delegated sessions or time window): admissibility and
  the in-sample gate use only tasks whose calls are ALL before the cut; `out_of_sample.quality` (a separate gate, with
  `required: false`) uses only tasks whose calls are ALL at or after it. A task spanning the cut, or joining to no call, is in
  neither, so later passing tasks cannot make a target admissible. The holdout gate is reported, not required to verify (it
  is usually too thin), but if its Wilson upper bound for a target is below P the result is not recommended, with the reason
  `holdout outcomes contradict the quality target`.
- **No recommendation** (exit 0): no admissible target or no rule that helps; the reasons are printed (for example
  `haiku: 3 recorded tasks, lower bound 0.44 < 0.80`).
- **`--write FILE`** writes the recommended policy only when there is one, as JSON `route simulate` accepts. It refuses an
  existing file (or dangling symlink) unless `--force`. The file is written to a temp file in the same directory, then
  `os.replace`d under `--force`, or exclusively hard-linked into place otherwise, so nothing is ever clobbered without
  `--force`; a failed write leaves no temp file.

`--json`: `schema: tokenscope.route.recommend.v1` with `label`, `sample`, `policy` (exactly the object `route simulate` reads),
`recommended`, `in_sample` / `out_of_sample` (full simulate output), `candidates`, `admissible_targets`,
`inadmissible_targets`, `reasons` and `caveats`.

Caveats: those of `simulate`, plus the in-sample/holdout label. The quality evidence comes from different tasks than the
calls moved. Test the policy with a paired experiment or `tokenscope eval` before relying on it.
