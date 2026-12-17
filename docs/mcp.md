# MCP server (`tokenscope mcp`)

Status: **unreleased**. A read-only MCP server that lets Claude Code, Codex or any MCP client ask TokenScope about your own token usage. It speaks JSON-RPC 2.0 over stdio (newline-delimited, protocol revision 2025-06-18; it also accepts 2024-11-05; 2025-03-26 is not offered because it allows JSON-RPC batches, which are not supported). Standard library only.

## Set up

Claude Code:

```bash
claude mcp add tokenscope -- tokenscope mcp
```

Codex, in `~/.codex/config.toml`:

```toml
[mcp_servers.tokenscope]
command = "tokenscope"
args = ["mcp"]
```

Add `--home <hermes home>` to point at a different ledger home (default: as for the other commands).

## Tools

All tools take `days` (1-90, default 7; `context_waste`, `recommendations` and `cache_efficiency` read tool results and are capped at 30) and, except `compare_agents`, `agent` (`all`, `hermes`, `claude-code`, `codex`; default `all`). Each returns a short text and `structuredContent`.

| Tool | Use it when you ask | Returns |
| --- | --- | --- |
| `usage_summary` | how many tokens, and where | totals, per day, per model (top 10), per agent; calls with unknown usage |
| `expensive_sessions` (`limit` 1-50, default 10) | which sessions used the most | session id (8 hex), agent, model, calls, weighted units, peak prompt size, cache rebuilds, duration |
| `context_waste` | why context fills up | repeated reads, very large tool results, idle-gap cache rebuilds (counts and token estimates), plus the Hermes context meter |
| `recommendations` | what to change | the `optimise` findings: evidence level, impact, risk, limitations, how to verify |
| `cache_efficiency` | how well caching works | cache-read share, cache-write tokens, per day and model, idle rebuilds |
| `compare_agents` | how Hermes, Claude Code and Codex compare | calls, weighted units, cache share, unknown counts and what each source cannot measure |

Weighted units are a proxy for token load, not billing; no dollar or savings figure is ever returned. Missing usage stays `null` and is counted as unknown, never as zero. Claude Code and Codex are read from transcripts, so they have no latency (`latency_available: false`), and some of their token fields can be unknown.

## Privacy and safety

- Read-only: every tool is annotated `readOnlyHint: true`, `destructiveHint: false`, `openWorldHint: false`, `idempotentHint: true`. The server writes nothing, makes no network call and runs no model.
- Results hold aggregates and identifiers already in your ledgers (model names, 8-hex session ids, tool names). They never include prompts, replies, file paths, file names or command lines.
- Bounds: arguments are validated (unknown parameters are rejected, values are never echoed), a result is at most 64 KiB, a request line at most 1 MiB. A malformed or oversize line gets a JSON-RPC error and the server keeps running; it exits cleanly at end of input.
- Text that originates in session logs (model, tool and project names, finding titles) is stripped of control characters and paths, capped at 80 characters (300 for advice prose), and Claude Code path-encoded project dirs lose this machine's home prefix (`source-repos-my-app`; a dir outside it becomes an opaque `project-<hex>`), so no user name or absolute path is returned. A finding's `worst` is returned only for kinds on an allow-list (tool name or idle-gap bucket), never a file or command.
- Cost: a result is memoised for the same tool and arguments until a ledger file changes (or a minute passes), and the ledgers are scanned once per call. Unknown-parameter errors are a fixed text.
- The server opens ledgers with SQLite `mode=ro`: it never creates or migrates a database, but SQLite itself may leave empty `-wal`/`-shm` files beside a WAL ledger. Stray `print` output from any module is routed to stderr.
- Errors use fixed text (`isError: true`); details go to stderr. stdout carries only JSON-RPC.

## Directories

A local stdio server is not a hosted app. OpenAI's public plugin directory lists local stdio MCP servers only for approved partners, so use the config above rather than expecting a listing. The Claude Code and Codex plugin packages that bundle this server are a separate step.
