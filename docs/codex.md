# Codex

`tokenscope ingest codex` reads OpenAI Codex session files (CLI, `codex exec` and the desktop app) read-only and records one usage row per model response as agent `codex`, so every report shows it as `agent:codex`.

```bash
tokenscope ingest codex                  # ~/.codex (or $CODEX_HOME), everything on disk, incremental
tokenscope ingest codex --dry-run --json # map and validate only; counts and plan windows
tokenscope ingest codex --since 7        # only calls from the last 7 days
tokenscope ingest codex --full           # ignore the checkpoint and re-read every file
```

## What is read

`sessions/**/*.jsonl` and `archived_sessions/*.jsonl` under the Codex home (`--codex-dir`, else `$CODEX_HOME`, else `~/.codex`). Archived `*.jsonl.zst` files are read only on Python 3.14+ (stdlib `compression.zstd`); on older Pythons they are counted as `zst_unsupported` and no dependency is added. Symlinks, junctions and anything resolving outside the directory are not followed (`skipped.link`). Only `session_meta`, `turn_context`, `token_usage_record`, `token_count` and `task_complete` lines are parsed; every other line is dropped on a substring test before JSON parsing.

## What is never stored

Prompts, replies, tool calls and their output, reasoning, instructions, `cwd`, git data, file names and paths, account and user ids. Rows hold identifiers (model, provider, session and turn ids), timestamps and token counts. The checkpoint holds a SHA-256 of each file path plus size and mtime, never the path.

## Field mapping

| Codex field | TokenScope field |
| --- | --- |
| `token_usage_record.usage.input_tokens` | `input_tokens` (total prompt, cache reads and writes included) |
| `usage.cached_input_tokens` | `cached_input_tokens` (subset of input) |
| `usage.cache_write_input_tokens` | `cache_write_tokens` (absent stays unknown, never 0) |
| `usage.output_tokens` | `output_tokens` |
| `usage.reasoning_output_tokens` | `reasoning_tokens` (subset of output) |
| `payload.model`, else the latest `turn_context.model` | `model` |
| `thread_id` (else `session_id`), `turn_id` | `session_id`, `turn_id` |
| `session_meta.model_provider` (else `openai`) | `provider` |
| line timestamp | `started_at` |

`event_id` is `cx-` + a hash of thread id and response id, so re-ingesting counts a response once. Files from older builds have no `token_usage_record`; for those only, `token_count` events (`info.last_token_usage`) are used, repeated emissions with an unchanged cumulative total are dropped, and the id is a hash of the session and the cumulative total. A file is never counted from both sources. Values that break the ledger rules (for example cached above input) are skipped as `rejected_invalid`.

Subagent threads (`session_meta.source` is an object) are recorded as `main` under their own thread id and counted as `subagent_threads`. Turns that ended in an error carry no usage; they are counted as `failed_turns` (and `usage_limit_turns` for `usage_limit_exceeded`) and never recorded as zero rows.

## Incremental runs

A file whose size and mtime match the checkpoint (`<home>/tokenscope/agents/codex/tokenscope/codex-checkpoint.json`) is skipped. A grown file is re-read; idempotent ids make that safe. The checkpoint is written after a successful record only, and not on `--dry-run` or `--since`.

## Plan windows

The output also shows the newest `rate_limits` snapshot Codex wrote (5h and weekly windows, percent used, reset time, plan type). These are percentages **reported by Codex**, not TokenScope measurements; they are read by `tokenscope ingest codex` and never stored. A window whose reset time has passed is marked stale.

## Not visible

- Per-tool token cost: Codex records usage per response, not per tool call, so `tools`/`waste` have no Codex tool rows.
- Dollar cost, plan quota and remaining capacity.
- Cache writes on builds that do not report them (shown as unknown).

## Compatibility

The session format is internal to Codex and version-sensitive. Observed: Codex CLI 0.163.0 through Desktop 0.178.0-alpha.5. Unknown shapes are skipped and counted, not guessed. Not confirmed: whether `reasoning_output_tokens` is included in `output_tokens` for every model (it is a subset in all data inspected, and rows violating this are rejected).
