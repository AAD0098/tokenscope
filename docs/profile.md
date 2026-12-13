# tokenscope profile

The efficiency profiler for agent context: like `py-spy` or `perf`, but for what an agent keeps in its prompt. Read-only, local, no model calls, no telemetry. It reads the same ledgers and Hermes `state.db` files as `today`, `tools` and `waste`.

```
tokenscope profile [--days 7] [--session ID] [--profile P] [--source hermes|claude-code|all] [--claude-dir D] [--top 5] [--json] [--home H]
                   [--multipliers JSON] [--results FILE]
```

Weighted units are a proxy for relative cost, not billing; there are no dollar figures anywhere. Try it on synthetic data: `tokenscope demo --out DIR` then `tokenscope profile --home DIR` ([demo.md](demo.md)).

## Sections (aggregate mode)

| Section | Meaning | Source |
|---|---|---|
| header | window, calls, sessions, profiles (agents show as `agent:<name>`), total weighted units | ledgers |
| WHERE THE CONTEXT WENT | tokens split into **cache reads** (history re-read each call), **cache writes** (new or rebuilt context), **uncached input** and **output**; share is of all those tokens | ledger columns, exact as reported |
| TOP CONTEXT CONSUMERS | tool / MCP server groups ranked by estimated re-read tokens | `attrib.tools_report` over state.db tool results |
| REPEATED FILE READS | the same `read_file` path read more than once in one session; tokens = every read after the first | `attrib.waste_report` |
| EXPENSIVE TOOL OUTPUTS | results over 20K tokens, with the worst tool group | `attrib.waste_report` |
| IDLE CACHE REBUILDS | a call writing >= 30K cache tokens after > 5 min idle (the cache expired) | `attrib.waste_report` |
| INEFFICIENT SESSIONS | sessions with at least one flag, heaviest first | see below |
| EFFICIENCY VS OUTCOMES | weighted units per verified success, n, 95% bootstrap interval | `outcomes` (store or `--results`) |
| FIRST FIX | the single largest finding by tokens, with its fix hint | `summary.first_action` |

### How the numbers are computed

- **Unknown is not zero.** A call whose input or output tokens were not reported is counted ("unknown usage") and left out of every sum. A known call with NULL cache fields adds no cache share and is counted separately. If nothing is known the value is `unknown` (`null` in JSON).
- **Tool tokens are estimates:** result tokens = characters / 4. Re-read tokens = result tokens x assistant turns after the result, counted only up to a detected compression summary; where none is detectable the figure is an upper bound (the report says for how many results).
- **Session flags:** `context > 120K` (peak prompt of a main call); `N idle rebuilds`; `anomalous vs other sessions` = modified z-score (median/MAD on log1p weighted units, the `anomalies` scoring, threshold 3.5) against the other sessions of this window, only with >= 7 peers, only for the 50 heaviest. This is a within-window comparison, not the trailing baseline of `tokenscope anomalies`. `rebuilds` counts main calls after the first that wrote >= 30K cache tokens and read fewer than they wrote (an incremental append that mostly hits the cache is not a rebuild), idle or not; both modes use the same count.
- **Outcomes:** `outcomes.join` + `outcomes.report` over the outcome store (`<home>/tokenscope/outcomes.jsonl`, rows recorded in the window) or `--results`. Tasks are joined to ledger rows of the window only. With no store the section prints how to start: `tokenscope outcome run --id ID -- pytest`. Fewer than 30 joined tasks is flagged as a small sample. Association, not proof.
- **Bars** use block characters, and `#`/`.` when stdout cannot encode them.

## Session mode

`--session ID` (full id, or a prefix of the 8-character hash shown in other reports) prints one row per call: index, time offset, prompt tokens, cache read / write, output, the tool results that entered the prompt before that call (group and estimated tokens), `REBUILD after idle ...` flags, a prompt-growth sparkline, totals, and the findings above restricted to that session. Long sessions show flagged and tool-heavy calls plus both ends; `--json` has every call. Delegated child sessions are separate sessions.

## JSON

`schema: "tokenscope.profile.v1"`, `mode: "aggregate" | "session"`, then `usage`, `consumers`, `waste`, `inefficient_sessions`, `outcomes`, `first_fix` (aggregate) or `totals`, `timeline`, `waste` (session). Consumers must branch on `mode`: the two modes share the schema id but not every key. Known calls whose cache fields are NULL are reported apart (`cache_unreported`), never as uncached; a window with no calls has `usage.empty_window: true`. `--session` loads that session's calls without the `--days` cutoff. Only 8-character session hashes are emitted, never raw ids, prompts or replies.

## Exit codes

0 ok; 2 unknown or ambiguous `--session`; 3 no ledger under the home.

## Limits

- Tool-result sections need Hermes `state.db` or, with `--source claude-code|all`, Claude Code transcripts (read at report time, never stored; see `docs/claude-code.md`). `--source claude-code` limits usage to `agent:claude-code` (run `tokenscope ingest claude-code` first) so both halves describe one agent, and combining it with a `--profile` that leaves that agent out exits 2 instead of silently ignoring the filter; `all` adds Claude Code tool results unless `--profile` leaves out `agent:claude-code`. Other SDK agents (`agent:<name>`) have no tool results, so they appear in usage sections only. Further sources can be passed to `profile.build(rows, meta, results, ...)` as extra list items (same dict shape as `sources.load_tool_results`).
- Estimates (chars/4, upper bounds, heuristics) are labelled as such; the cache split is only as exact as the provider's reported usage.
- Observe-only: the profiler never changes a config or a session.
