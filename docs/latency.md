# `tokenscope latency`

Per model (or provider, or profile): how long main calls take to start streaming, how fast they stream, how long they
take in total, and the weighted cost per call beside it. Read-only, offline, from the local ledger.

```
tokenscope latency [--days 7] [--by model|provider|profile] [--multipliers JSON] [--profile P ...] [--home DIR] [--json]
```

## What is recorded

From 0.6 the observer stores Hermes' `first_chunk_at` (the client-side wall-clock time the first stream chunk arrived)
and `finish_reason` from `post_api_request`, in a side table `request_timing(event_id, first_chunk_at,
finish_reason)`. The `requests` table is unchanged, so an earlier release still writes to an upgraded ledger after a
downgrade; after an upgrade back, the observer deletes (once per connection, from housekeeping) timing rows whose request an older release pruned.

| `first_chunk_at` in the hook | stored | reported as |
| --- | --- | --- |
| a time | that time | measured |
| `None` (not streamed, or no chunk) | NULL | `not_streamed` |
| key absent (Hermes without it, auxiliary calls, rows before 0.6), or not a time | no row | `not_recorded` |

Auxiliary calls and failed attempts have no timing.

## Metrics

| metric | definition |
| --- | --- |
| TTFC (time to first chunk) | `first_chunk_at - started_at`. p50 with a distribution-free 95% interval for the median (order statistics, exact binomial up to n=1000), p90, p95 |
| output tokens/s | `output_tokens / (ended_at - first_chunk_at)`. Calls whose stream lasted under 0.2 s are counted as `too_short` and left out; calls with unknown output tokens as `output_unknown` |
| total duration | `ended_at - started_at`, p50 and p95, successful main calls except retried ones |
| weighted/call | mean weighted units over calls with known usage (`weighted_unknown_calls` counts the rest). A proxy, not money |
| failed attempts | `api_request_error` rows, split into 429, 5xx and other |
| TTFC by prompt/cache | p50 TTFC by prompt size (`<8K`, `8K-32K`, `32K-128K`, `>=128K`) and cache state (`warm` when cache reads are at least half the prompt) |

`small_sample` is true below 30 measured calls (a rule of thumb, not a test).

## What this can and cannot separate

- **TTFC is not prefill.** It is network round trip + provider queueing + prefill + any time Hermes spends before the
  request leaves, measured on the client. Nothing in the ledger separates these. Comparing TTFC by prompt size and cache
  state is the closest proxy: if TTFC grows with prompt size on cold calls but not warm ones, prefill dominates; a flat
  high TTFC across sizes points at queueing or network.
- **Retried calls are kept apart.** Hermes stamps `started_at` once before its retry loop, and `post_api_request` does
  not carry a retry count. A success whose request id also has a failed attempt (`api_request_error`, same session) is
  reported as `retried`, with its own TTFC median, and never mixed into the clean figures. Retries Hermes handles without
  firing `api_request_error` cannot be seen and would inflate TTFC.
- **Output tokens/s includes reasoning and tool-call tokens** and any client-side stall in reading the stream.
- **Invalid timings** (first chunk before the start or after the end, beyond 1 ms) are counted and left out.
- Percentiles are nearest-rank over the sample. The interval describes this sample, not the provider in general.
