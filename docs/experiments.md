# Experiments: which cost lever actually saves tokens?

Proxy, not billing. Stdlib only, zero model calls. **Association, not proof**: the report shows what moved after a
change, never that the change caused it. Tokenscope never edits Hermes config; the human applies the change, the tool
only records it and reads `config.yaml` (values of five keys) to check it was really set.

```
tokenscope experiment start E1 --lever idle_compact_after_seconds=3600 --from now --profile default --note "..."
tokenscope experiment list
tokenscope experiment report E1 [--control PROFILE] [--results FILE ...] [--json]
tokenscope experiment stop E1
tokenscope compress-audit [--days 30] [--profile P] [--json]
```

State is `~/Documents/TokenScope-Reports/experiments.json` (`--store` overrides), written atomically (temp file +
`os.replace`). `--from` is ISO-8601 (naive = local time) or `now`. `--lever KEY[=VALUE]`: a dotted name is reduced to its
last part (`compression.threshold_tokens` -> `threshold_tokens`); `=VALUE` is what you expect to be set.

## Method

- **Windows.** AFTER = start .. stop (or now). BEFORE = the same length immediately before start. Also a 14-day
  baseline immediately before start. Only the affected profile(s) are compared.
- **Normalised metrics** (so volume does not confound): weighted units per main call; per main-session-hour; cache_write,
  cache_read and output share of weighted units; mean/median prompt per call; calls per session; sessions above 160K;
  compression events (`aux_task == 'compression'`) and the cache_write over the next two main calls; idle-gap rebuilds
  (a main call after a >1h gap that writes >=30K cache) and their tokens; active days and total calls; model mix.
  Weighted units use the default weights (uncached 1, cache_read 0.1, cache_write 1.25, output 5) and the configured
  model multipliers.
- **Compression event.** For each compression call: last main call before, next two main calls after, same
  `session_id`. "Rebuilt" = the next main call reads <10% of its prompt from cache. A compression that continues in a
  child session shows as "no call after" and is excluded from the rebuild share (the `n_after` column says how many).
- **Interval.** Per session: weighted units / call. Bootstrap (stdlib `random`, fixed seed, 2000 draws) resamples
  *sessions*, not calls, on each side; the 90% interval is the 5th-95th percentile of mean(after) - mean(before),
  reported relative to the before mean.
- **Verdict.** `too little data` unless >=30 sessions each side, or >=10 sessions and >=3 active days each side.
  `improved` needs the interval entirely below 0, a >=10% reduction, and no rise in the share of compressions followed by
  a rebuild. `worse` = interval entirely above 0. Otherwise `no detectable change` (a note says if it was only below the
  10% threshold). The same comparison is made against the 14-day baseline.
- **Neutral control.** The same windows and comparison on a profile the lever does not touch (busiest other profile,
  or `--control`). Its change is shown as "control profile change"; if it moved the same way (or its interval overlaps), `improved` is downgraded to `inconclusive (control moved similarly)`, and a model-mix shift above 15 points gives `inconclusive (model mix shifted)`.
- **Quality guard.** Outcomes (the outcome store written by `tokenscope outcome record|run`, or `--results` files) are
  joined to the ledger as in `tokenscope outcomes`. An outcome counts only if it covers at least one call of an affected
  profile (known usage or not) and ALL its calls fall inside BEFORE or inside AFTER, so its cost never crosses the start;
  an outcome whose session spans a window edge is skipped and counted. Per side: pass rate and weighted units per
  verified success (a lower bound when some calls have unknown usage, which the report says). With >=10 outcomes each
  side, the 90% Newcombe (hybrid score) interval of after - before pass rate gives `held` (lower end >= -10 points),
  `regressed` (interval entirely below 0) or `unclear`. It is `not checked` with fewer outcomes, with no verified success
  on either side, or when two outcomes share a call (they are not independent: record one outcome per session). The
  ledger is read from 2 days before the earliest window so a session that began earlier shows as spanning; a session
  with a longer gap across that edge can still be anchored late. The top-level `VERDICT` is the cost verdict gated by
  quality: `improved` stays only when quality `held`; otherwise it reads `improved (quality unclear)` /
  `improved (quality not checked)`, a regression turns it into `rejected (quality regressed)`, and any other verdict
  gains `(quality regressed)`. `vs_same_length` keeps the ungated cost verdict. Skipped outcomes are counted by reason.
- **Next steps.** The report ends with `NEXT:` lines: keep it running, record outcomes, revert, or keep the change.
- **Config check.** The lever keys (`threshold_tokens`, `proactive_prune_tokens`, `idle_compact_after_seconds`,
  `target_ratio`, `protect_last_n`) are read at `start`. The report warns if the lever was not set at start, differs from
  the expected value, or has changed since.
- **Confounders, always listed:** model mix (flagged above 15 points), project mix, workload size.

## What "meaningful" means (declared before looking)

>=10% fewer weighted units per call, 90% interval excluding 0, no rise in compression-after-rebuilds, and pass rate
held: >=10 outcomes each side and a 90% interval that rules out a drop of more than 10 points. Quality is only as good as
the outcomes you record (tests, exit codes, reviews); with none, the verdict says `quality not checked`.

## Catalogue

| id | lever | how measured |
|---|---|---|
| E1 | `idle_compact_after_seconds=3600` on `default` | idle rebuilds count/tokens, cache_write share, wu/call |
| E2 | CCE-first / line-range reads habit | `tokenscope tools`: cce call share, repeated reads; wu/call |
| E3 | terminal output cap plugin (future) | `tools --terminal` result tokens and re-read; wu/call |
| E4 | lower base prompt on `default` | median prompt, `whatif` (g) predicted vs measured |
| E5 | compression threshold change | run only after `compress-audit` shows the current events' cost (n per profile) |

`tokenscope whatif` (g) bounds what a smaller base prompt could save (5/10/15K per call, upper bound) and (h) lists the
weighted units spent on 1M-context variants in sessions that never passed 160K. They are simulations, not experiments.
