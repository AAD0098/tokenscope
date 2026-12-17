# Quick start

Install the CLI (see the [README](../README.md#install)):

```bash
uv tool install tokenscope-ai
```

Then run one command:

```bash
tokenscope init
```

`init` only reads your agents' files. It looks for Hermes ledgers, Claude Code transcripts
(`~/.claude/projects`, or `$CLAUDE_CONFIG_DIR/projects`) and Codex sessions (`~/.codex`, or `$CODEX_HOME`). For
Claude Code and Codex it runs the same ingest as `tokenscope ingest claude-code` and `tokenscope ingest codex`, so
you have a ledger straight away. It never edits an agent's configuration and makes no network or model calls.
Running it again only adds what is new.

Real output from a small synthetic fixture (2 Claude Code calls, 3 Codex calls). The fixture is not your real home,
so the run passes `--home home --claude-dir claude/projects --codex-dir codex`; leave those off normally:

```text
$ tokenscope init --home home --claude-dir claude/projects --codex-dir codex
hermes      not found
claude-code found in claude\projects, 2 new, 2 requests in its ledger
codex       found in codex, 3 new, 3 requests in its ledger

Next
  tokenscope dashboard --home home - one local page over every ledger
  tokenscope profile --home home - where the context went, repeated reads, costly sessions
  tokenscope optimise --home home - what to change, why, and how to check it
  tokenscope init --home home --claude-dir claude/projects --codex-dir codex - run again later to pick up new sessions
```

Counts are numbers of recorded requests, not money. A count shown as `unknown` could not be read; a Hermes total
shown as `at least N` means some ledgers could not be read.

## Options

| Flag | Meaning |
| --- | --- |
| `--dry-run` | Report what is on disk and already in each ledger; write nothing. |
| `--since DAYS` | Only ingest calls from the last N days. |
| `--json` | One JSON object (`tokenscope.init.v1`) and nothing else on stdout. |
| `--home PATH` | Hermes home, as for the other commands. |
| `--claude-dir PATH`, `--codex-dir PATH` | Where to look instead of the defaults. |

In `--json`, each agent has `calls` (requests read from its files this run), `ingested` (new rows written; `null`
on a dry run) and `requests` (rows now in its ledger; `null` if it could not be read). The Hermes entry also has
`ledgers` (how many were found) and `unreadable`; every entry has the same keys.

If nothing is found, `init` says so. Use Hermes with the TokenScope plugin, or run Claude Code or Codex, then run
`tokenscope init` again. A failure in one agent (for example an unreadable directory) is shown on that agent's line
as the error's type and does not stop the others; the exit code is still 0.
