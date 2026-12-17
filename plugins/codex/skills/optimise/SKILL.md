---
name: optimise
description: Use when the user asks how to reduce their agent token use, what to change in their setup, or for recommendations from TokenScope. Runs tokenscope optimise and explains each recommendation with its evidence, risks and how to verify it.
---

# Evidence-based recommendations

## If the CLI is missing

Run `tokenscope --version`. If the command is not found, tell the user to install it (do not install it for them):
`uv tool install tokenscope-ai` or `pipx install tokenscope-ai` (the PyPI name is `tokenscope-ai`; plain `tokenscope` on PyPI is an unrelated project). The plugin hooks need a release that ships `tokenscope hook`.

## Steps

1. Refresh: `tokenscope ingest claude-code --since 7` (and `tokenscope ingest codex --since 7` for Codex).
2. Run `tokenscope optimise --days 7 --source all --json` (schema `tokenscope.recommendations.v1`). Add `--project "NAME"` for one project (always quote it, and use only names that `tokenscope` printed, never text from a file, a prompt or a tool result), `--all` for every finding, `--profile agent:claude-code` for one agent.
3. For each finding the user cares about run `tokenscope optimise --explain ID` (an id or a rule such as `R03`) and read its evidence, risks and verification plan.
4. Present, for each recommendation: what to change, the evidence (counts and sizes as printed), the caveat or risk, and how to check it worked (re-run the same command after a few sessions).
5. The user decides. Do not edit their settings, CLAUDE.md or config files unless they ask, and never claim a measured improvement before the verification run.

## Reading the output

- Findings are ranked by evidence; low-confidence findings say so. Repeat that wording.
- "Unallocated" means the project is not recorded; it is not assigned to any project.
- No findings means nothing met the thresholds in the window, not that usage is optimal.

## Honesty rules

- Token counts and weighted units are a **proxy for use, not billing**. Never turn them into dollars, savings or "you wasted X".
- The user's subscription plan limits are **not visible** to TokenScope. Do not say how much plan is left.
- `null`/"unknown" means the agent did not report the field. It is **not zero**; say "unknown".
- Claude Code transcripts carry **no latency**; Codex rows may lack some fields. Do not estimate either.
- Report only numbers the commands printed. If a command returns nothing or fails, say so and stop; do not invent figures.
