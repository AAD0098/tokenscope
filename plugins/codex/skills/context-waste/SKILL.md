---
name: context-waste
description: Use when the user asks why an agent session was expensive, where context is wasted, which files were read repeatedly, which tool or MCP results are oversized, or how context grew. Reads local transcripts and ledgers for Claude Code and Hermes.
---

# Where context is wasted

## If the CLI is missing

Run `tokenscope --version`. If the command is not found, tell the user to install it (do not install it for them):
`uv tool install tokenscope-ai` or `pipx install tokenscope-ai` (the PyPI name is `tokenscope-ai`; plain `tokenscope` on PyPI is an unrelated project). The plugin hooks need a release that ships `tokenscope hook`.

## Steps

1. Make sure the ledger is current: `tokenscope ingest claude-code --since 7`.
2. Repeated reads and oversized results (Claude Code transcripts and Hermes together):
   - `tokenscope waste --source all --days 7 --json`
   - `tokenscope tools --source all --days 7 --json` (add `--terminal` to break terminal calls down by command family)
   - one-page view with outcomes: `tokenscope profile --source all --json`
3. Context growth and cache rebuilds per session: `tokenscope sessions --json --profile agent:claude-code`.
4. Report, for each finding: what it is (file basename or tool/MCP name), how many times, the size, and the session it came from. Rank by size times repeats as the command ranks them.
5. Suggest the cheap remedy only when the evidence supports it: read a file once and keep the part you need, filter or cap a large tool result, start a fresh session when context has grown a lot, compact earlier. Point to `optimise` for evidence-backed recommendations.

## Reading the output

- `waste` and `tools` hold a file path or command only in memory for the report and print basenames and families; do not ask for full paths.
- `--source codex` does not exist for `tools`/`waste`: Codex rollouts are ingested as usage rows only, so say tool-level waste is not available for Codex.
- A repeated read is not always waste (the file may have changed). State that.

## Honesty rules

- Token counts and weighted units are a **proxy for use, not billing**. Never turn them into dollars, savings or "you wasted X".
- The user's subscription plan limits are **not visible** to TokenScope. Do not say how much plan is left.
- `null`/"unknown" means the agent did not report the field. It is **not zero**; say "unknown".
- Claude Code transcripts carry **no latency**; Codex rows may lack some fields. Do not estimate either.
- Report only numbers the commands printed. If a command returns nothing or fails, say so and stop; do not invent figures.
