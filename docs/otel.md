# OpenTelemetry ingest

TokenScope can read LLM-call usage from OpenTelemetry data and record it in a per-agent ledger (see [sdk.md](sdk.md)), so
`report`, `latency`, `export` and the other usage commands show it as `agent:<name>`. Stdlib only, offline, metadata only.

```text
tokenscope ingest otlp [FILE|-] [--agent NAME] [--dry-run] [--json] [--home H]
tokenscope otlp-receiver [--port 4318] [--host 127.0.0.1] [--agent NAME] [--home H] [--max-bytes N]
```

## Formats

- **OTLP/JSON only**: an `ExportTraceServiceRequest` (`resourceSpans`) or `ExportLogsServiceRequest` (`resourceLogs`).
  Metrics documents are counted and skipped.
- One document, or NDJSON with one document per line (the OpenTelemetry Collector `file` exporter format). A UTF-8 BOM is
  ignored. `intValue` may be a string, `timeUnixNano` may be a string or a number.
- **Protobuf is not supported.** Set `OTEL_EXPORTER_OTLP_PROTOCOL=http/json`, or have the Collector's file exporter write
  JSON. The receiver answers `415` to `application/x-protobuf`; the CLI says so and exits 3.

## Command

`ingest otlp` prints `documents, records, mapped, written, duplicates, rejected` and the skips by reason
(`--json` for the same as an object). It never prints record content; up to five `rejected by validate` reasons are shown
(they do not repeat values).

| Exit | Meaning |
|---|---|
| 0 | all mapped records written or already present (other event names are skipped, which is normal) |
| 1 | some record had a missing required field or was rejected by `sdk.validate` |
| 2 | ledger not writable |
| 3 | unreadable or invalid input (not JSON, protobuf bytes, not an OTLP request, bad `--agent`, no stdin) |

Agent name: `--agent`, else `claude-code` for Claude Code log events, else the resource `service.name` if it is a valid
agent name (`[a-z0-9][a-z0-9_-]{0,63}`), else the record counts as a missing required field (pass `--agent`).

## Mapping (a): GenAI spans

Spans as `tokenscope export --format otlp-json` writes them (attribute names pinned in [export.md](export.md)); only spans
whose `gen_ai.operation.name` is `chat`, `text_completion` or `generate_content` are mapped, others are skipped.

| Span field / attribute | Ledger field |
|---|---|
| `startTimeUnixNano`, `endTimeUnixNano` | `started_at`, `ended_at` (an unset or 0 end stays NULL) |
| `status.code` 2 (ERROR) | `outcome` failure; anything else success |
| `gen_ai.provider.name`, `gen_ai.request.model` | `provider`, `model` |
| `gen_ai.conversation.id` | `session_id` |
| `gen_ai.usage.input_tokens` | `input_tokens` (already the TOTAL prompt, as the export writes it) |
| `gen_ai.usage.output_tokens` | `output_tokens` |
| `gen_ai.usage.cache_read.input_tokens` | `cached_input_tokens` |
| `gen_ai.usage.cache_write.input_tokens` | `cache_write_tokens` |
| `error.type` (`_OTHER` = unknown, becomes NULL), `http.response.status_code` | `error_type`, `status_code` (failure only) |
| `tokenscope.kind`, `.api_mode`, `.retry_count`, `.reasoning_tokens` | same-named fields |
| `tokenscope.cache_write_5m_tokens`, `tokenscope.cache_write_1h_tokens` | same-named fields (the cache-write TTL split, as `tokenscope export` writes it). Claude Code's own log events carry no split, so those rows keep it NULL |

Round trip: exporting a ledger and ingesting the result into a fresh home gives the same rows (compared on every ledger
field the export carries; ids are re-derived, and `turn_id`, `request_id` and stream timing are not exported). Times keep
the export's microsecond precision, and an export writes `end = start` for a call with no `ended_at`, so that NULL comes
back as a zero-length call.

## Mapping (b): Claude Code log events

From [Claude Code's monitoring docs](https://code.claude.com/docs/en/monitoring-usage): `claude_code.api_request` and
`claude_code.api_error` log records, recognised by the `event.name` attribute (`api_request` / `api_error`). Every other
event (`user_prompt`, `tool_result`, ...) is skipped without being read.

| Attribute | Ledger field |
|---|---|
| `input_tokens` + `cache_read_tokens` + `cache_creation_tokens` | `input_tokens`. Claude Code's `input_tokens` EXCLUDES cache reads and writes; TokenScope's is the total prompt. If any of the three is missing the total is NULL (a missing count is not 0) |
| `cache_read_tokens` | `cached_input_tokens` |
| `cache_creation_tokens` | `cache_write_tokens` |
| `output_tokens` | `output_tokens` |
| `model` | `model` |
| `request_id` | `request_id` |
| `session.id` | `session_id` |
| `prompt.id` | `turn_id` |
| `duration_ms`, record time | `started_at`, `ended_at` (below) |
| `ttft_ms` | `first_chunk_at` (below) |
| `status_code` (`api_error` only) | `status_code` |
| (constant) | `provider` = `anthropic`; `outcome` success for `api_request`, failure for `api_error` |

`api_error` carries no token counts, so its usage stays NULL. Its `error` attribute is a message and is never read; the docs
list no error type, so `error_type` stays NULL. `api_mode`, `kind` (always `main`), `retry_count` and `reasoning_tokens`
are not in the docs for these events and stay NULL/default.

**Timing (our interpretation; the docs do not say).** The docs list `duration_ms` as "Request duration" and the event as
"logged for each API request", with token counts that exist only once the response is complete. So the event time (the log
record's `timeUnixNano`, else the `event.timestamp` attribute, else `observedTimeUnixNano`) is taken as the END of the
request: `ended_at` = event time, `started_at` = event time - `duration_ms`. With no `duration_ms`, `started_at` is the
event time and `ended_at` stays NULL. `first_chunk_at` = `started_at` + `ttft_ms` (the docs: "milliseconds from the start of
the request until the first event of the API's response stream"), kept only when `ttft_ms` is within `duration_ms`.

## Privacy

Each mapping reads an allowlist of attributes and nothing else: the names in the two tables above plus `event.name`,
`event.timestamp`, `event.sequence` and the resource `service.name`. Everything else is never looked at, stored or logged:
the log body, `user.email`, `user.account_uuid`, `user.account_id`, `organization.id`, prompt, response or tool content,
`error` messages, `cost_usd` and any other money field (weighted units are a proxy, never money). `sdk.validate` still
applies: non-identifier strings are rejected and a rejection message never repeats the value. As in [sdk.md](sdk.md),
validation is by shape: do not put an email in a field that is mapped (`session.id`, `model`).

## Idempotency

`event_id` is a SHA-256 of the agent and stable source ids: span = trace id + span id; log event = event name + `request_id`,
or, when the event has none, its timestamp + `session.id` + `event.sequence`. Re-ingesting the same file, or a receiver
getting a retried export, writes 0 new rows.

**Assumption (unverified).** Log events keyed by `request_id` are assumed to carry one `request_id` per API request, so an
exporter retry of the same batch dedupes. If Claude Code reused a `request_id` across its own client-side retries of one
logical request, those attempts would merge into one row. The monitoring docs page
(https://code.claude.com/docs/en/monitoring-usage, read 2026-12-13) did not state either way in the part available to us,
nor whether `timeUnixNano` is set on log records (hence the `event.timestamp` fallback), so neither is verified.

## Receiver

Off by default: nothing listens until you run `tokenscope otlp-receiver`, in the foreground (Ctrl-C stops it). Local only.

- Binds `127.0.0.1` (default), `::1` or `localhost`; any other `--host` is refused (exit 3) before binding.
- `POST /v1/traces` and `POST /v1/logs` only; other paths 404, other methods (including `OPTIONS`) 405. No CORS headers.
- The `Host` header must be loopback (DNS-rebinding guard), else 403.
- `Content-Type` must be `application/json` (a `charset` parameter is allowed), else 415 (protobuf included).
  `Content-Encoding` must be absent or `identity` (no gzip), else 415.
- `Content-Length` is required (411) and capped by `--max-bytes` (default 4 MiB, else 413). Bad JSON is 400.
- Success is `200 {}`; records rejected by validation come back as `{"partialSuccess": {"rejectedLogRecords": N}}`
  (`rejectedSpans` for traces). A ledger that cannot be written is 503.
- Hardening: a request with an `Origin` header is refused (403; exporters never send one, browsers always do). A
  `Content-Length` over 15 digits is 413 before it is parsed. The whole body must arrive within 30 s, at most 8 requests
  are handled at once (more get 503), and ledger writes are serialised by a lock. On Windows the port is bound with
  `SO_EXCLUSIVEADDRUSE` (no `SO_REUSEADDR`), so no other process can share it. Every error is a JSON `{"error": ...}`
  that never repeats the method, request line or body; an unexpected failure is `500 {"error": "internal error"}`.
  Numbers outside int64 / 2^53 in timestamps and durations are treated as absent, never an exception.
- Input: NDJSON is split on `\n` only (U+2028 and similar inside strings are fine); stdin is read as UTF-8.
- It logs counts to stderr, never bodies or headers. There is no authentication: anything on this machine that can reach
  the port can write usage rows, which is why it is loopback only. Run it only while you need it.

### Claude Code setup

Send Claude Code's log events to the receiver (names from Claude Code's monitoring docs):

```bash
tokenscope otlp-receiver --port 4318 &    # keep it running while you work

export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
claude
```

The exporter variables apply to all signals; only logs are read, so leave `OTEL_METRICS_EXPORTER` unset (the receiver
answers `/v1/metrics` with 404). Claude Code tags every event with `user.email` and account ids; they are ignored here, but
they still travel to whatever endpoint you configure, which is why this receiver accepts loopback only.

## Not covered

- Export does not write time to first chunk or finish reason: the pinned semantic conventions are not vendored in this
  repo, so no attribute name for them is used. Ingest therefore cannot read them from spans either.
- Claude Code traces (beta) and metrics are not ingested; only the two log events above.
