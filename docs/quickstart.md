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
(`~/.claude/projects`, or `$CLAUDE_CONFIG_DIR/projects`), Codex sessions (`~/.codex`, or `$CODEX_HOME`) and OpenCode
databases (`$OPENCODE_DATA_DIR`, else `$XDG_DATA_HOME/opencode`, else `~/.local/share/opencode`). It ingests the last
three with the same code as `tokenscope ingest <agent>`, so you have a ledger straight away, then shows the finding
`tokenscope optimise` ranks first. It never edits an agent's configuration and makes no network or model calls.
Running it again only adds what is new.

Real output from the synthetic first-run fixture (`python scripts/bench_firstrun.py --out DIR`: 40 Claude Code calls
with known waste, 240 Codex calls, 20 OpenCode calls). The fixture is not your real home, so the run passes the
directories explicitly; leave those flags off normally:

```text
$ tokenscope init --home home2 --claude-dir userhome/.claude/projects --codex-dir userhome/.codex --opencode-dir userhome/.local/share/opencode
hermes      not found
claude-code found in userhome\.claude\projects, 40 new, 40 requests in its ledger
codex       found in userhome\.codex, 240 new, 240 requests in its ledger
opencode    found in userhome\.local\share\opencode, 20 new, 20 requests in its ledger

First thing to look at  [INVESTIGATE]  R01-8b4e2a
  Large results from Bash
  estimated context exposure tokens: up to 2.4M (77.8% of window)
  Evidence: observed
  Action: Narrow or paginate this tool's output (offsets, filters, result limits, targeted queries) before it enters context.
  Details and how to verify a change: tokenscope optimise --home home2 (4 more finding(s))

Next
  tokenscope optimise --home home2 - every finding: what to change, why, and how to check it worked
  tokenscope dashboard --home home2 - one local page over every ledger
  tokenscope profile --home home2 - where the context went, repeated reads, costly sessions
  tokenscope init --home home2 --claude-dir userhome/.claude/projects --codex-dir userhome/.codex --opencode-dir userhome/.local/share/opencode - run again later to pick up new sessions
```

The finding is the top `investigate`, `experiment` or `verified` finding of `tokenscope optimise` over the last 7
days, with the same evidence level and wording; observations and "collect evidence" items are never shown first. If
nothing qualifies, `init` says so plainly; that is a result, not a failure. Tool-output findings need tool data, which
today comes from Hermes and Claude Code; Codex and OpenCode contribute usage, cache and timing only (see
[integration capabilities](integration-capabilities.md)).

Counts are numbers of recorded requests, not money. A count shown as `unknown` could not be read; a Hermes total
shown as `at least N` means some ledgers could not be read.

## Options

| Flag | Meaning |
| --- | --- |
| `--dry-run` | Report what is on disk and already in each ledger; write nothing. |
| `--since DAYS` | Only ingest calls from the last N days. |
| `--json` | One JSON object (`tokenscope.init.v1`) and nothing else on stdout. |
| `--home PATH` | Hermes home, as for the other commands. |
| `--claude-dir PATH`, `--codex-dir PATH`, `--opencode-dir PATH` | Where to look instead of the defaults. |

In `--json`, each agent has `calls` (requests read from its files this run), `ingested` (new rows written; `null`
on a dry run) and `requests` (rows now in its ledger; `null` if it could not be read). The Hermes entry also has
`ledgers` (how many were found) and `unreadable`; every entry has the same keys. `first_finding` is `null` on a dry
run or when no agent was found, `{"id": null, ...}` when nothing qualifies, `{"error": "<class name>"}` if the
analysis failed (the ingest still counts), and otherwise the finding's `id`, `rule`, `status`, `evidence_level`,
`title`, `action`, `impact`, `share_of_window_input` and `inspect` commands.

If nothing is found, `init` says so. Use Hermes with the TokenScope plugin, or run Claude Code, Codex or OpenCode, then run
`tokenscope init` again. A failure in one agent (for example an unreadable directory) is shown on that agent's line
as the error's type and does not stop the others; the exit code is still 0.

## Next: check that a change actually helped

1. **Baseline.** `tokenscope optimise` shows each finding with an evidence level (observed, inferred, simulated,
   experimentally verified) and a "how to check it" step. Nothing is called a saving.
2. **Change one thing** the finding suggests (for example, cap a tool's output). Note the date.
3. **Verify.** After enough new sessions, `tokenscope experiment` compares before and after with seeded bootstrap
   intervals, and `tokenscope outcomes` joins your test or eval results so that a cheaper run that fails more often
   is not counted as better. See [recommendations](recommendations.md) and [outcomes](outcomes.md).

To report a problem or share results, `tokenscope share` prints a sanitised summary (counts and rule outcomes only;
no paths, project, session, model, tool or file names). See [validate.md](validate.md).
