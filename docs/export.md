# Export

`tokenscope export` writes ledger rows out for other tools. It is offline (no network, no model calls) and read-only
over the ledgers. Only what is already in the ledger is exported: counts, model and provider names, timings, error
types. No prompt text or file paths exist there, and none are exported.

```text
tokenscope export --format {csv,jsonl,otlp-json} [--out PATH] [--force] [--days N | --since ISO]
                  [--profile P ...] [--home H] [--include-session-ids] [--all-outcomes]
```

- Default rows: successful calls from every profile. `--all-outcomes` adds failed calls.
- `--days N` / `--since ISO` (ISO-8601; no zone means UTC) limit by call start time.
- Output goes to stdout (always UTF-8 bytes, whatever the console codepage), or to `--out`, written to a private temp
  file in the target directory and then linked or renamed into place, so a reader never sees half a file (on filesystems without hard links the final name is claimed empty first and then replaced whole). The file is created owner-only (mode 0600 on POSIX). An existing
  `--out` file is refused (exit 2) unless you pass `--force`; the check is the exclusive create itself, so there is no race.
- An unknown `--profile` selects nothing: the export is empty (header only for CSV).

## Privacy

Event, session and turn ids are replaced by 8-hex-character SHA-256 prefixes (the same short form the reports use).
`--include-session-ids` exports them raw. Nothing else is added: no working directory, project or state.db data.

## CSV / JSONL columns

`profile, event_id, session_id, turn_id, kind, outcome, provider, model, api_mode, aux_task, started_at,
started_at_epoch, ended_at, ended_at_epoch, duration_ms, retry_count, error_type, status_code, input_tokens,
output_tokens, cached_input_tokens, cache_write_tokens, reasoning_tokens, weighted, cache_write_5m_tokens, cache_write_1h_tokens` (the last two are empty/null when the TTL split is unknown; they are appended so existing column positions do not move)

- `started_at` / `ended_at` are ISO-8601 UTC; the `_epoch` columns are Unix seconds.
- Unknown is not zero: a NULL stays an empty CSV cell, or `null` in JSONL.
- `input_tokens` already includes cached reads and writes (as everywhere in TokenScope).
- `weighted` is the `diagnose` default-weights proxy (uncached 1, cache read 0.1, cache write 1.25, output 5). It is a
  proxy, not billing; it is empty unless both input and output tokens are known (missing cache fields count as no cache
  read or write).
- CSV only: a text cell starting with `=`, `+`, `-`, `@`, tab or CR gets a leading `'` so a spreadsheet does not run it
  as a formula. JSONL and OTLP keep values verbatim.

## OTLP/JSON

An `ExportTraceServiceRequest`-shaped document: `resourceSpans` -> `scopeSpans` -> `spans`, one `CLIENT` span per call
named `chat {model}`. Times are Unix nanoseconds as strings; `traceId` (32 hex) and `spanId` (16 hex) are derived by
hashing the profile and event id, so re-exporting gives the same ids. Resource: `service.name = hermes-agent`,
`tokenscope.version`. Unknown values are omitted, never zero. Status is OK for success, ERROR otherwise.

### Semantic-convention version

Attribute names follow the OpenTelemetry GenAI semantic conventions, pinned to
**`open-telemetry/semantic-conventions-genai` v0.1.0** (which depends on semantic-conventions v1.45.0). These
conventions are in **Development** status: names can change between releases, so the pin is also written in
`tokenscope/export.py` (`SEMCONV`) and in every document's scope attributes. In this release
`gen_ai.usage.cache_creation.input_tokens` was renamed `gen_ai.usage.cache_write.input_tokens`; TokenScope uses the new
name. `gen_ai.system` is long superseded by `gen_ai.provider.name`.

| Ledger column | Span attribute |
| --- | --- |
| (constant) | `gen_ai.operation.name` = `chat` |
| provider | `gen_ai.provider.name` |
| model | `gen_ai.request.model` (also the span name) |
| session_id (hashed unless `--include-session-ids`) | `gen_ai.conversation.id` |
| input_tokens | `gen_ai.usage.input_tokens` |
| output_tokens | `gen_ai.usage.output_tokens` |
| cached_input_tokens | `gen_ai.usage.cache_read.input_tokens` |
| cache_write_tokens | `gen_ai.usage.cache_write.input_tokens` |
| error_type (failed calls) | `error.type` (`_OTHER` if unknown) |
| status_code | `http.response.status_code` |
| profile, kind, outcome, api_mode, aux_task, retry_count, reasoning_tokens, weighted | `tokenscope.<name>` (`tokenscope.weighted_units` for weighted) |

Values are mapped as recorded: no provider name is rewritten to the spec's well-known list.
