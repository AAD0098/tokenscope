# `tokenscope cache-sim`: how much traffic a semantic cache could have served

```
tokenscope cache-sim [--days 30] [--thresholds 1.0,0.9,0.8,0.7] [--ttl-hours 168] [--include-followups]
                     [--include-tool-turns] [--answer-agree 0.5] [--json] [--profile P ...] [--home DIR]
```

An offline simulation. No cache is built or consulted, no model is called, and `state.db` and the ledgers are opened read-only.
Output is in weighted proxy units, not money. Exit 3 on a bad flag (for example `--thresholds 0,2`), no ledger, or unreadable data.
Claude Code transcripts are out of scope for v1: only Hermes `state.db` messages joined to the Hermes ledger are read.

## What is computed

A **turn** is one user message (active, not a compressed-summary row) plus everything until the next user message of the same
session. Its cost is the weighted units of the ledger rows (all kinds, successful) of that session that started inside the turn.
Rows with unknown usage are left out of the sums and counted; a turn with no usable row has **unknown cost**: counted, never priced 0.

For every threshold in the sweep a separate **cache** is simulated over the eligible turns in time order. A turn **hits** when a live
entry with the same profile and recorded model (of the turn's first main call) has identical normalised text (exact) or a word
3-shingle Jaccard at or above the threshold (near; texts under 3 words compare as word sets); the best entry is the most similar,
ties by the most recently inserted. Only **misses are inserted**, and an entry lives `--ttl-hours` from its insertion: a hit does not
refresh it and is never itself stored, so a chain A, A', A'' is judged against A and cannot drift. Normalising is NFKC, casefold,
collapsed whitespace, capped at 20,000 characters. `1.0` means exact only. Turns with unknown cost fill the cache as entries but a
hit on one is never counted as a saving (`unknown_cost_hits_not_counted`).

Only turns of the last `--days` are read. Whether a turn is a session's first looks at **every** user row of the session, including
inactive and compressed-summary rows, and a session with a parent session is never a first turn.

An inverted shingle index keeps matching roughly linear. A shingle held by more than 200 live entries cannot discriminate, so its
lookup is skipped when generating candidates, and the skips are counted (`assumptions.skipped_shingle_lookups`, and the turns affected in
`turns_with_skipped_lookups`, per threshold; also printed). Every candidate is then scored by its true Jaccard, so a shared template
preamble does not understate similarity; the skip can only lose a near hit whose other shingles all differ, never invent one.

## Exclusions (counted by reason)

Excluded by default, first matching reason wins:
- `followup`: not the first user turn of its session; the answer depends on history. `--include-followups` lifts it.
- `tool_dependent`: an assistant message in the turn called tools. `--include-tool-turns` lifts it.
- `mutable`: the text contains a time or state word on a whole-word match (`MUTABLE_WORDS` in `tokenscope/cachesim.py`:
  today, now, latest, current, yesterday, tomorrow, this week, status, recent and a few relatives).
- `empty_text`: no user text (for example image only).
- `unknown_cost`: see above (still used as cache entries, never counted as savings).

The report also gives, per reason, the exact repeats among the excluded turns: traffic that is **redundant but not safely cacheable**
(`turns`, their `units`, and `unknown_cost_turns` counted apart, never added as 0).

An unreadable `state.db` (a sqlite error) exits 3; a profile is never skipped silently. `--ttl-hours` must be > 0 and `--answer-agree`
in [0, 1], otherwise exit 3.

## Wrong-hit proxy

For each hit, the recorded final assistant text of the hit turn is compared with the stored entry's (word-set Jaccard).
Below `--answer-agree` (default 0.5, the headline) the hit is **divergent**: serving the cached answer would have differed materially
from what the model actually gave, so it is likely wrong or stale. An empty answer on either side is divergent at any cut-off. Each
threshold block also reports the divergent hits and net saving at cut-offs 0.3, 0.5 and 0.7 (`by_answer_agree`).
Independent generations of a correct answer often differ in wording, so the proxy over-counts wrong hits and the net is biased pessimistic. Per threshold the report gives eligible turns, exact and near hits, divergent
hits, the **optimistic saving** (all counted hit units) and the **net saving** (agreeing-hit units minus divergent-hit units: a wrong hit saves
nothing and costs a re-ask), each as units and as a percentage of the eligible-turn units **and** of all turn units, so the ceiling
against total spend stays visible. A hit with no answer text on either side counts as divergent.

It is a proxy: near-identical text can still need a different answer, different wording can be equivalent, and excluded follow-ups
are where most agent traffic is, so the cacheable share is a lower bound of redundancy, not of savings. The TTL and the profile and model keying are assumptions.

## Privacy

Message text is processed in-process only. Neither the text report nor `--json` contains prompt or response text, hashes of text or session ids: only counts, units and percentages.

`--json`: `schema: tokenscope.cachesim.v1` with `label`, `assumptions`, turn counts, `exclusions`, `redundant_but_excluded`, one block per threshold and `caveats`.
