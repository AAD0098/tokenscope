# tokenscope whatif

`tokenscope whatif [--days 14] [--profile P] [--json] [--summary-tokens 4000] [--refetch 0.10] [--rewrite-base]`

An offline **SIMULATION** (proxy, not billing; stdlib only, no model calls, ledgers and state.db opened read-only).
It replays each session's per-call prompt sizes from the ledger with one policy applied and prints the change in
weighted units (uncached 1, cache_read 0.1, cache_write 1.25, output 5, times configured model multipliers) against
the actual weighted units, per profile and in total. Negative = saving. Session ids never appear in the output.

## Policies

| row | what is simulated |
|---|---|
| compress at 60/80/100/120K | when a call's context exceeds C, reset it to session base + summary (4K). Charged: summary written once, summary output tokens; the base stays cached (`--rewrite-base`: base rewritten too, pessimistic). |
| clip results to 2/5/10/20K | every tool result larger than K loses (size-K) tokens from the call that first carries it (comes out of its cache write) and every later call (comes out of cache read). |
| mask results older than 5/10/20 turns | a result older than M main calls is replaced by a 50-token stub in later calls. |
| hand off after >1h idle rebuild | a call that rewrites >=30K tokens of cache after a gap >1h is replaced by a fresh session: base + summary written, summary output charged. |
| clip terminal only to K | the clip policy restricted to `terminal` results. |
| 1M variant below 160K | not a counterfactual: weighted units of sessions whose state.db model has `[1m]` and whose context never reached 160K. |
| (g) smaller base prompt | not a replay: per profile, the median base prompt (smallest cache_read+cache_write of a session's first 5 calls) and the weighted-unit change if every main call read X in 5/10/15K fewer cache-read tokens (capped at the call's actual read; nothing else charged, so an upper bound). |
| (h) model downshift candidates | per-profile table of the 1M-variant row above. |

Base = the smallest prompt seen in that session. Result size = chars/4. Result-to-call alignment is by timestamp.

## Assumptions (printed on every run; they bias toward lower simulated use, so every row is an upper bound)

- Clip/mask: `--refetch` (default 10%) of the removed tokens is fetched again once: one cache write plus one cache read.
- Masking old results rewrites the middle of the prompt, which in reality invalidates the cache after that point;
  this is **not** charged. Compression is likewise charged only for the summary, not the call that reads the old context to write it.
- Only `main` calls change; auxiliary/compression calls and calls without a session id stay as recorded.
- Results from before the window are not applied; sessions that straddle the window start use their in-window calls only.
- Unknown usage is never counted as 0. A call without reported input/output tokens is left out of the baseline, and a
  `main` session with any such call is left out whole (baseline, policies, base prompt and 1M rows), because the replay
  needs every prompt size in order. The counts are in `left_out` (`unknown_usage_rows`, `unknown_usage_sessions`,
  `known_rows_in_those_sessions`, and `session_profiles`: the profiles whose rows are now partial) and on a `left out:` line. A profile with no call left shows `unknown` (`null`).
- Rows are sensitive to the compression assumption: with the base prompt cached, lower caps save; with `--rewrite-base`
  the same caps can cost more. Always run both before acting.

## What this cannot tell you

- **Task quality is not measured.** Clipped, masked or summarised context may make the agent redo work, ask again, or
  fail; the re-fetch parameter is a guess, not an observation.
- It does not know whether Hermes can actually apply a policy, nor Anthropic's real cache behaviour (TTL, prefix
  matching, minimum cacheable size). See the Hermes levers report for what is configurable.
- It is not a bill: weights and multipliers are a proxy for subscription use, not prices.
- Chars/4 token estimates and the timestamp alignment of results to calls are approximate.
- Past usage is not future usage: the simulation holds the agent's behaviour fixed.
