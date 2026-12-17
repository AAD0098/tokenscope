---
name: usage
description: Use when the user asks what their AI agents used today or this week, how usage splits across Claude Code, Codex and Hermes, which models or sessions were the heaviest, or whether usage is trending up. Reads the local TokenScope ledgers.
---

# Agent usage, across agents

TokenScope keeps one local ledger per agent: Hermes profiles, `agent:claude-code` and `agent:codex`. The plugin hooks refresh the Claude Code and Codex ledgers in the background after a session; this skill reads them.

## If the CLI is missing

Run `tokenscope --version`. If the command is not found, tell the user to install it (do not install it for them):
`uv tool install tokenscope-ai` or `pipx install tokenscope-ai` (the PyPI name is `tokenscope-ai`; plain `tokenscope` on PyPI is an unrelated project). The plugin hooks need a release that ships `tokenscope hook`.

## Steps

1. Refresh first if the user needs the very latest session (idempotent, read-only on the transcripts):
   `tokenscope ingest claude-code --since 2` and/or `tokenscope ingest codex --since 2`.
2. Pick the window and run it with `--json`:
   - today (rolling 24 h): `tokenscope today --json`
   - this week: `tokenscope week --json` (add `--calendar` for the calendar day or Monday-start week)
   - daily trend: `tokenscope trend --json`
   - by model: `tokenscope models --json`
   - costly sessions: `tokenscope sessions --json`
   Narrow to one agent with `--profile agent:claude-code` or `--profile agent:codex`.
3. Summarise: totals per agent, the top models, and the top sessions (what made them heavy: many calls, large context, cache rebuilds). Use the session ids as printed.
4. Offer the next step: `context-waste` for why a session was heavy, `optimise` for what to change.

## Reading the output

- Input, output, cache-read and cache-write tokens are reported separately; "weighted units" combine them with fixed weights and are comparable only within TokenScope.
- A day with no data is a gap (not covered), not a quiet day.
- Different agents count tokens differently (Codex input includes cached tokens). Compare shape and trend, not exact totals across agents.

## Honesty rules

- Token counts and weighted units are a **proxy for use, not billing**. Never turn them into dollars, savings or "you wasted X".
- The user's subscription plan limits are **not visible** to TokenScope. Do not say how much plan is left.
- `null`/"unknown" means the agent did not report the field. It is **not zero**; say "unknown".
- Claude Code transcripts carry **no latency**; Codex rows may lack some fields. Do not estimate either.
- Report only numbers the commands printed. If a command returns nothing or fails, say so and stop; do not invent figures.
