# Recording usage from any agent (`tokenscope.sdk`)

Hermes calls are recorded by the observer. Any other agent or script can record the same metadata with the SDK or `tokenscope record`; every existing report then sees it. Stdlib only, offline, no prompt or response text.

## Event: `tokenscope.usage.v1`

One JSON object per LLM call. Unknown keys are rejected. A missing field is stored as NULL, never 0.

| Field | Required | Meaning |
|---|---|---|
| `agent` | yes | Your agent's name, `[a-z0-9][a-z0-9_-]{0,63}` |
| `event_id` | yes | Identifier unique per call; recording it twice counts it once |
| `outcome` | yes | `success` or `failure` |
| `started_at` | yes | Epoch seconds |
| `schema` | no | If present, must be `tokenscope.usage.v1` |
| `ended_at`, `first_chunk_at` | no | Epoch seconds; `started_at <= first_chunk_at <= ended_at` |
| `kind` | no | `main` (default) or `auxiliary` |
| `provider`, `model`, `api_mode`, `session_id`, `turn_id` | no | Identifiers (letters, digits, `_.:/@+-`, max 256, no spaces, no URLs) |
| `request_id` | no | Defaults to `event_id` |
| `retry_count`, `status_code` | no | Integer; `status_code` 100-599 and only with `failure` |
| `error_type` | no | Identifier, only with `failure` |
| `input_tokens` | no | **TOTAL prompt tokens, including cache reads and cache writes.** Not the uncached remainder |
| `output_tokens` | no | Output tokens, including reasoning |
| `cached_input_tokens` | no | Part of `input_tokens` read from cache |
| `cache_write_tokens` | no | Part of `input_tokens` written to cache |
| `reasoning_tokens` | no | Part of `output_tokens` |
| `cache_write_5m_tokens`, `cache_write_1h_tokens` | no | The cache-write TTL split (a 1h write costs more than a 5m one). Omit when unknown: NULL is stored, never 0. When `cache_write_tokens` is also given, a given part must not exceed it and both parts must add up to it |
| `finish_reason` | no | Identifier; `kind` main only, as is `first_chunk_at` |

Providers that report uncached input separately (for example Anthropic's `input_tokens`) must send `uncached + cache_read + cache_write` as `input_tokens`. Inconsistent values (cache tokens above the total, `ended_at` before `started_at`, ...) are rejected, never fixed up. Integers are 0 to 2147483647.

## Storage

`<home>/tokenscope/agents/<agent>/tokenscope/ledger.sqlite3`, with `<home>` as for the other commands (`--home`, `TOKENSCOPE_HOME`, `HERMES_HOME` root, default Hermes home). An agent directory is shaped like a profile directory, and the `requests` table is the same one the observer writes (stream timing goes in `request_timing`). Reports show agents as `agent:<name>` (a colon cannot occur in a Hermes profile name) in summary, report, export, check, outcomes, latency and the other usage commands. Hermes-specific views (context meter, handoff, cachebust, experiments, state.db joins) leave them out. An empty `<agent dir>/tokenscope/exclude` file leaves an agent out of reports, as for profiles. `--profile agent:NAME` selects one.

Retention matches Hermes ledgers (`TOKENSCOPE_RETENTION_SECONDS`, default 7 days): each write prunes one bounded batch of expired rows from that agent's ledger, so an agent that stops recording keeps its last rows until it writes again. The ledger size cap (`TOKENSCOPE_MAX_BYTES`, default 64 MiB) applies, and a write beyond it fails rather than dropping data. Writes commit agent by agent: when one agent's ledger fails, agents written before it keep their rows; rerunning the same input is safe (idempotent). Agent names are Hermes-style ids (`[a-z0-9][a-z0-9_-]{0,63}`) and Windows device names (`con`, `nul`, `com1`, ...) are refused; a directory under `tokenscope/agents/` with any other name is ignored by reports.

## Idempotency

`event_id` is the ledger key: re-recording an event is a no-op (`record` returns False, the CLI counts it under `duplicates`). Use a stable id per call (a provider request id or a UUID) so a retried upload does not double count.

## Privacy

Only identifiers, numbers and timestamps are stored. Strings that are not identifiers (spaces, URLs, over 256 characters) and unknown keys are rejected, and a rejection message never repeats the value. There are no fields for prompts, responses, account ids or money (weighted units are a proxy, not cost). Validation is by shape, not meaning: an identifier may contain `@`, `:` and `/`, so an email or a key-shaped string sent in `session_id` or `model` would be stored as given. Send opaque ids there, never an email, account id or secret.

## Python

```python
from tokenscope import sdk

sdk.record({'agent': 'my-bot', 'event_id': 'req_123', 'outcome': 'success', 'started_at': t0, 'ended_at': t1,
            'provider': 'anthropic', 'model': 'claude-x', 'input_tokens': 1200, 'cached_input_tokens': 900,
            'output_tokens': 80})            # True when new; ValueError when invalid
written, rejected = sdk.record_many(events)   # rejected: [(index, reason)]
sdk.validate(event)                           # normalised dict or ValueError

with sdk.track('my-bot', provider='anthropic', model='claude-x') as call:
    reply = client.call(...)
    call['input_tokens'], call['output_tokens'] = reply.total_prompt, reply.out
```

`track` times the block and records `success`, or `failure` with the exception's type name (the exception is re-raised). A recording problem is logged, never raised.

## CLI

```
tokenscope record events.ndjson            # or '-' / no file for stdin; one JSON object also works
tokenscope record --dry-run events.ndjson  # validate only
```

Prints `written N, duplicates N, rejected N` and up to five `line N: reason` lines (no event content). Exit 0 all recorded, 1 some rejected, 2 ledger not writable, 3 unreadable input.
