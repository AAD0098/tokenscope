# Claude Code

`tokenscope ingest claude-code` reads Claude Code's local transcripts (read-only) and records one usage row per API
response as agent `claude-code`. Every usage report (`today`, `week`, `models`, `sessions`, `trend`, `anomalies`,
`outcomes`, `report`, `check`, `export`) then shows it as `agent:claude-code`. `tokenscope tools` and `tokenscope waste`
read the same transcripts at report time (`--source claude-code`) for repeated file reads and expensive tool/MCP
results. No network, no model call, nothing leaves the machine.

```
tokenscope ingest claude-code [--claude-dir DIR] [--since DAYS] [--dry-run] [--json] [--home HOME]
tokenscope tools|waste --source hermes|claude-code|all [--claude-dir DIR]
```

Transcripts: `--claude-dir`, else `$CLAUDE_CONFIG_DIR/projects`, else `~/.claude/projects` (a Claude config dir that
contains `projects/` is accepted too). Every `*.jsonl` below it is read: `<project>/<session>.jsonl` and subagent files
`<project>/<session>/subagents/agent-*.jsonl`. Default `--since`: everything still on disk (Claude Code prunes old
transcripts itself). Output: files scanned, calls (unique API responses), written, duplicates (already recorded),
skipped by reason (counts only), and `merged_lines` (repeated lines of one response, see below).

## Mapping (`tokenscope.usage.v1`)

| Field | From |
|---|---|
| `agent` / `provider` / `outcome` / `kind` | `claude-code` / `anthropic` / `success` / `main` |
| `event_id` | `cc-` + sha256 of `requestId` and `message.id` (stable: re-running counts nothing twice) |
| `model` | `message.model` (`<synthetic>` placeholder messages are skipped) |
| `session_id` | `sessionId` |
| `started_at` | the line's `timestamp` (see below) |
| `input_tokens` | `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`; NULL if any part is missing |
| `cached_input_tokens` / `cache_write_tokens` | `cache_read_input_tokens` / `cache_creation_input_tokens` (NULL if missing) |
| `output_tokens` | `output_tokens` (NULL if missing) |
| `ended_at`, `first_chunk_at` | always NULL |

Unknown is NULL, never 0; reports leave such rows out and count them.

## Dedupe rule

Claude Code writes one transcript line per content block of a response (thinking, text, each `tool_use`), each
repeating the response's `usage`. Key = (`message.id`, `requestId`). `input_tokens` and cache counts are identical across
the repeats; `output_tokens` is a running value that only grows while streaming (checked on real transcripts: in every
group where it differed, the last line held the maximum). TokenScope keeps the first timestamp and the **largest**
`output_tokens`. Lines with neither id are skipped (`no_response_id`). The same response appearing in two files counts
once per run. The same response in two files is merged first (first timestamp, largest `output_tokens`, missing input parts filled
from later lines). A file modified in the last 120 s may still be streaming: its newest response is left out
(`skipped.in_progress`) and picked up by the next run. A single content block that takes longer than 120 s to
generate (a long thinking block, a large Write) can still be stored with a partial `output_tokens`; since v0.8.2 a later
run completes that row in place (`upgraded` in the JSON output): `output_tokens` is raised to the larger value and input
parts that were unknown are filled. Nothing is ever lowered and no second row is added, so ingest stays idempotent and
an older copy of a transcript cannot undo a later run. `--since` is judged
on a response's first line.

## Time, subagents

`started_at` is when Claude Code wrote the first line of the response, not when the request began. Transcripts have no
request start/end, so **latency and time-to-first-chunk are not available** (latency rows need `ended_at`/`first_chunk_at`, which are NULL) and
idle-gap cache rebuild findings cannot be computed.

Subagent calls are ordinary usage rows (`kind` stays `main`: `tokenscope.usage.v1` allows only `main` and `auxiliary`, and
`auxiliary` means something else) and keep the `sessionId` Claude Code writes for them, which
is the parent session's: their cost belongs to that session. For tool results a subagent is its own context
(`session` = `<sessionId>:<agent file>`): a file it re-reads is waste in its own context, not the parent's.

## Tool results (`tools`, `waste`)

One entry per `tool_result`: tool name (`Read`, `Bash`, `PowerShell`, `Grep`, `Glob`, `WebFetch`, `mcp__server__tool`
grouped as `mcp:server`), size (characters of text; images count 0), `later_calls` = later deduped API calls in the
same context until a compaction (`system` line `subtype: compact_boundary`, or a user line with `isCompactSummary`).
Results with no later compaction are an upper bound, as for Hermes. `Read` counts as a file read (repeated reads of one
path in one context are flagged; a re-read of a different `offset`/`limit` slice of the same file is also counted, so
this can over-report), `Bash`/`PowerShell` get command families from a fixed allow-list. Sizes are `chars / 4` estimates.

## What it cannot see

- Timing (above), cost in money, and server-side metering: token counts are what Claude Code logged; your plan's
  limits are not in transcripts.
- Failed requests (API errors are not usage rows), retries, and calls made outside transcripts (e.g. `--no-session-persistence`).
- Transcripts Claude Code has deleted. Run ingest periodically (hook below) before they age out.
- If you also use the OTLP source (`docs/otel.md`) for the same agent name, the two have different `event_id`s and
  would double count: use one source per agent.

## Privacy

Only token counts, model, session id and timestamps are written, to `<home>/tokenscope/agents/claude-code/`. Prompts,
replies, tool inputs/outputs, file paths, command lines, file names and project directory names are never written;
`tools`/`waste` hold a Read path and Bash command in memory for one report and print basenames (waste) or families only.
Unreadable or corrupt lines are skipped and counted; error messages carry no transcript content.

## Auto-ingest at session end

The simplest way is the [TokenScope plugin](plugins.md): `claude plugin marketplace add bdaly3412/tokenscope` and `claude plugin install tokenscope@tokenscope`. Its hooks start a detached, debounced ingest and never block or fail a session. The manual alternative follows.

Claude Code's `SessionEnd` hook runs a command when a session terminates (reference:
https://code.claude.com/docs/en/hooks, retrieved 2026-12-13). In `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionEnd": [
      { "hooks": [ { "type": "command", "command": "tokenscope ingest claude-code --since 2" } ] }
    ]
  }
}
```

The hook receives session JSON on stdin, which TokenScope ignores. Re-ingesting is idempotent. This blocks until the ingest finishes (seconds on a large history, past the default 1.5 s `SessionEnd` budget), which is why the plugin uses `tokenscope hook claude-code` instead.

## Safety limits

Symlinks and junctions (files or directories) and files resolving outside the transcripts dir are never followed
(`skipped.link`); unreadable directories are counted (`skipped.unreadable_dir`). A line over 16 MiB is skipped without
being loaded (`skipped.oversize_line`). Values of an unexpected JSON type are ignored, never an error. `waste --source
claude-code` uses only the `agent:claude-code` ledger rows for its request findings. Error messages are fixed text.
