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
