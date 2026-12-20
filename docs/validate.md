# Validate TokenScope yourself

A short procedure for anyone testing TokenScope independently, on any OS, without sharing private data. It takes
about five minutes and makes no network or model calls after installation.

## 1. Known-answer test (synthetic, no agent needed)

From a clone of the repository:

```bash
python scripts/bench_firstrun.py --out /tmp/ts-firstrun     # any empty directory
```

This writes a synthetic home (40 Claude Code calls with planted waste, 240 Codex calls, 20 OpenCode calls), then runs
`tokenscope init` and `tokenscope optimise` against it with `HOME` pointed into that directory, so your real files are
never read. It prints one JSON object. A correct build shows:

| Field | Expected |
| --- | --- |
| `init.agents_found` | `["claude-code", "codex", "opencode"]` |
| `init.agents_missed` | `[]` |
| `init.first_finding_in_init_output` | `true` |
| `optimise_default.findings` | includes `["R01", "investigate"]` and `["R02", "investigate"]` |
| `commands_to_first_actionable_finding` | `1` |

Pass `--cli "tokenscope"` to test an installed copy instead of the checkout.

## 2. Your own data

```bash
tokenscope init        # finds your agents, ingests usage read-only, shows the top finding
tokenscope optimise    # every finding, its evidence level, and how to check a change helped
```

Questions worth answering in a report: did `init` find every agent you use? Is the first finding something you
recognise and could act on? Is anything labelled as observed that should be an estimate, or the other way round?

## 3. Share the result safely

```bash
tokenscope share > tokenscope-share.json
```

`share` is built from an allowlist, not by redacting: it copies out versions, OS family, per-agent ledger row counts,
coverage counts, capability levels and, per finding, only the rule, status, evidence level and share of window input.
Paths, project and session identifiers, model, tool, server and file names, finding ids and all free text cannot
appear, because they are never read into the output (`tests/test_share.py` plants each of them and checks). Read the
file before you post it, then attach it to an issue.

## What this does not establish

A finding is evidence about your past sessions, not proof that a change will help. Whether a change helped is a
separate before/after measurement (`tokenscope experiment`, with `tokenscope outcomes` for task quality). No output is
a bill; token weights are a proxy.
