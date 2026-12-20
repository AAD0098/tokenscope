# OpenCode

`tokenscope ingest opencode` reads OpenCode's local session database (OpenCode v2) read-only and records one usage row per assistant message as agent `opencode`, so every report shows it as `agent:opencode` alongside Claude Code and Codex.

```bash
tokenscope ingest opencode                  # everything in the database
tokenscope ingest opencode --dry-run --json # map and validate only; counts
tokenscope ingest opencode --since 7        # only calls from the last 7 days
```

## What is read

`opencode.db` and any per-release-channel `opencode-<channel>.db` files directly under the OpenCode data directory (`--opencode-dir`, else `$OPENCODE_DATA_DIR`, else `$XDG_DATA_HOME/opencode`, else `~/.local/share/opencode`). `--opencode-dir` may also point at the database file itself. Each database is opened with SQLite's read-only mode: the database file is never modified (SQLite may still create its `-shm` sidecar if OpenCode keeps the database in WAL mode). Only the `session_message` table's `assistant` rows are read, and the SQL itself extracts only the mapped fields (timestamps, token counts, identifiers, error type and status) with `json_extract`, so prompt, reply, tool and error text never leaves the database file. OpenCode v1.x stored sessions as JSON files and has no such database; an install without a `session_message` table is counted as `no_session_message_table` and contributes nothing. A message with neither token counts nor an error is counted as `no_usage`; a message without a completion time (still streaming or cut off) is counted as `in_progress` and left for a later run.

## What is never stored

Prompts, replies, tool calls and their output, error messages, titles, directories and paths. Rows hold identifiers (model, provider, session id), timestamps and token counts.

## Field mapping

| OpenCode field (`session_message.data`) | TokenScope field |
| --- | --- |
| `tokens.input` + `tokens.cache.read` + `tokens.cache.write` | `input_tokens` (total prompt; OpenCode's `input` is the non-cached part, so the parts are added; any missing part keeps the total unknown) |
| `tokens.cache.read` | `cached_input_tokens` |
| `tokens.cache.write` | `cache_write_tokens` (absent stays unknown, never 0) |
| `tokens.output` | `output_tokens` |
| `tokens.reasoning` | `reasoning_tokens` (subset of output) |
| `model.providerID`, `model.id` | `provider`, `model` |
| `session_id` | `session_id` |
| `time.created` (milliseconds) | `started_at` |
| `time.completed`, else `time.streamed` | `ended_at` |
| `time.firstToken` | `first_chunk_at` |
| `finish` | `finish_reason` |
| `error.type`, `error.status` | outcome `failure` with `error_type` and `status_code` |

`event_id` is `oc-` + a hash of the session and message id, so re-ingesting counts a message once, even when the same message appears in both `opencode.db` and a channel database. Values that break the ledger rules are skipped as `rejected_invalid`.
