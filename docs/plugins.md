# Plugins for Claude Code and Codex

Status: **unreleased** (on `main`, not yet in a tagged release). The plugins need the `tokenscope` CLI from PyPI (`uv tool install tokenscope-ai` or `pipx install tokenscope-ai`) at a release that ships `tokenscope hook`.

A plugin keeps your TokenScope ledger fresh while you work and adds four skills: `usage` (what your agents used, across agents), `context-waste` (repeated reads, oversized tool results, context growth), `optimise` (recommendations with evidence and caveats) and `dashboard`. This repository is its own marketplace.

## Install

Claude Code:

```bash
claude plugin marketplace add bdaly3412/tokenscope
claude plugin install tokenscope@tokenscope
```

Codex (CLI 0.163 or newer):

```bash
codex plugin marketplace add bdaly3412/tokenscope
codex plugin add tokenscope@tokenscope
```

Codex skips plugin hooks until you trust them: run `/hooks` in the Codex CLI, review the three TokenScope hooks and trust them. After an update that changes a hook, Codex asks again. Skills work without trusting hooks.

## Update and uninstall

| | Claude Code | Codex |
| --- | --- | --- |
| Update | `claude plugin marketplace update tokenscope` then `claude plugin update tokenscope@tokenscope` | `codex plugin marketplace upgrade tokenscope` |
| Uninstall | `claude plugin uninstall tokenscope@tokenscope` | `codex plugin remove tokenscope@tokenscope` |
| Remove the marketplace | `claude plugin marketplace remove tokenscope` | `codex plugin marketplace remove tokenscope` |

Plugin versions follow the repository version (0.10.0 is the first release that ships `tokenscope hook`), so an update arrives when a release bumps it.

`marketplace add bdaly3412/tokenscope` tracks the default branch, and a push to it changes the hook commands you run. To pin a release, add the marketplace at a tag: `claude plugin marketplace add bdaly3412/tokenscope#v0.10.0` (Claude Code) or `codex plugin marketplace add bdaly3412/tokenscope@v0.10.0` (Codex). Claude Code compares plugin versions to find updates, so a change to the hooks reaches you only with a version bump.

## What the hooks do

Both plugins hook `SessionStart`, `Stop` and `SessionEnd` and run `tokenscope hook <agent>`, guarded so a missing CLI does nothing (`command -v tokenscope ... || true`; for Codex the fallback prints `{}`, which Codex requires on stdout).

`tokenscope hook claude-code|codex`:

- reads and discards at most 64 KiB of stdin and never waits for it;
- starts one detached ingest and returns. Measured cold start on Windows 11 with Python 3.14, five runs of `python -m tokenscope.cli hook claude-code </dev/null`: 318 to 363 ms (median 357 ms; the run that spawns the child is included). A Claude Code `SessionEnd` hook has 1.5 s and Codex 3 s, so there is room, but the number depends on your machine and disk cache. `SessionStart` and `Stop` run `async` in Claude Code; `SessionEnd` stays synchronous;
- the child runs `tokenscope ingest <agent>` and records `<agent>.ok` only when that exits 0. With no `.ok` (a first run, or one that failed) it ingests everything, so a failed first ingest is retried by a later hook, at most once an hour. Otherwise it passes `--since` N days, N = max(2, days since the last successful start rounded up, plus 1), so a debounced or skipped run is covered by the next one;
- runs at most one ingest per agent at a time and starts at most one per 60 s. State is in `<home>/tokenscope/hooks/` (mode 0700 on POSIX): `<agent>.lock` (the child pid; reclaimed when the process is gone or after 6 hours), `<agent>.lock.guard` (an empty file; an OS file lock on it is held for an instant while the lock is checked and taken, so two hooks firing together never both start an ingest), `<agent>.stamp` (last start), `<agent>.ok` (last successful start), `hook.log`. Two concurrent ingests do not corrupt the ledger or duplicate rows (WAL; tested with two real processes). The background child waits 50 ms for a busy ledger, so it may lose to another writer: it then exits non-zero without an `.ok` and a later hook retries. A `tokenscope ingest` you run yourself waits up to 10 s;
- runs the child with the hook-state directory as its working directory and `python -P` (3.11+), so a `tokenscope` package in the repo you are working in is never imported. The child loads the very package the hook itself ran from, by its location, so it also works from a source checkout that is not installed, and nothing is added to `sys.path` or `PYTHONPATH`. The Codex Windows command sets `NoDefaultCurrentDirectoryInExePath=1`, so a `tokenscope.cmd` in the current directory is not run. `tokenscope` is resolved through `PATH`, so the order of your `PATH` is trusted;
- always exits 0 (an unknown agent name too, silently), prints nothing for Claude Code and `{}` for Codex, and on an error writes one fixed-text line (time, agent, event, exception class) to a 50-line `hook.log`. It never exits 2, which would block `Stop` in Claude Code.

If a hook is skipped and no later hook runs, nothing is ingested until the next session or a manual `tokenscope ingest <agent>`; ingestion is idempotent, so repeating it is safe. `<home>` is resolved as for every other command (`TOKENSCOPE_HOME`, else the Hermes home).

Claude Code on Windows runs hook commands in Git Bash (or PowerShell when Git Bash is missing; the guard `command -v` then fails and the hook does nothing). Git Bash does not search the current directory for commands.

## Privacy

Same as [claude-code.md](claude-code.md) and [codex.md](codex.md): the ingest reads local session files read-only and stores identifiers, model names, timestamps and token counts only. No prompts, replies, tool output, paths or commands are stored, and nothing leaves your machine. The hook itself discards its stdin.

## Do not double count

If you already send Claude Code (or Codex) telemetry to TokenScope through OTLP ([otel.md](otel.md)), do not also enable the plugin for that agent: the same calls would be recorded twice.

## What the plugins cannot see

Token counts are a proxy for use, not billing. Subscription plan limits are not visible (Codex session files carry its 5 h/weekly windows, Claude Code's do not). Claude Code transcripts have no latency. Hooks run only while the agent runs; a session that ended abnormally is picked up by the next ingest. The Codex transcript format is not a stable interface and may change.

## Layout and checks

`plugins/claude-code/` (`.claude-plugin/plugin.json`) and `plugins/codex/` (root `plugin.json`, the portable format; Codex CLI 0.163 installs it) each hold `hooks/hooks.json`, a README and `skills/`. The skills have one source, `plugins/shared-skills/`; `python scripts/sync_plugin_skills.py` copies them and a test fails on drift. Marketplaces: `.claude-plugin/marketplace.json` (Claude Code; Codex falls back to it) and `.agents/plugins/marketplace.json` (Codex, preferred when both exist). Check with `claude plugin validate plugins/claude-code --strict` and `claude plugin validate .`.

## Directories (not submitted)

- **Anthropic directory:** not submitted. The plugin passes `claude plugin validate --strict`; a submission would need an icon and the developer-portal flow, and that is a separate decision.
- **OpenAI public directory:** not submitted, and this plugin is not eligible: OpenAI states that plugins containing lifecycle hooks cannot be submitted and are not eligible for the public directory, and live capture needs the hooks. Install it from this marketplace. A hook-free, skills-only package would be a separate artifact.
