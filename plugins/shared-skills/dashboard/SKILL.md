---
name: dashboard
description: Use when the user wants to see their agent token usage visually, open the TokenScope dashboard, or browse sessions, models and trends in a browser. Starts the local read-only dashboard.
---

# Local dashboard

## If the CLI is missing

Run `tokenscope --version`. If the command is not found, tell the user to install it (do not install it for them):
`uv tool install tokenscope-ai` or `pipx install tokenscope-ai` (the PyPI name is `tokenscope-ai`; plain `tokenscope` on PyPI is an unrelated project). The plugin hooks need a release that ships `tokenscope hook`.

## Steps

1. Refresh the ledgers if the user wants current data: `tokenscope ingest claude-code --since 2`, `tokenscope ingest codex --since 2`.
2. Start it: `tokenscope dashboard --days 7` (opens a browser; use `--no-open` to only print the URL, `--port N` for a fixed port).
3. It runs in the foreground until Ctrl-C, so start it as a background process if your shell tool supports that, then give the user the printed URL (it carries a per-run token). Do not leave it running unasked: tell the user how to stop it.
4. Explain what the page shows: a "what to look at" strip, measured versus estimated headline numbers, usage by agent and model, a daily trend that draws uncovered days as gaps, top sessions, context and cache, and anomalies.

## Notes

- Loopback only and read-only: it never changes a ledger and makes no external request.
- Source switcher: Hermes profiles, Claude Code, Codex and SDK agents each show only what was ingested.

## Honesty rules

- Token counts and weighted units are a **proxy for use, not billing**. Never turn them into dollars, savings or "you wasted X".
- The user's subscription plan limits are **not visible** to TokenScope. Do not say how much plan is left.
- `null`/"unknown" means the agent did not report the field. It is **not zero**; say "unknown".
- Claude Code transcripts carry **no latency**; Codex rows may lack some fields. Do not estimate either.
- Report only numbers the commands printed. If a command returns nothing or fails, say so and stop; do not invent figures.
