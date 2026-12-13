# Install

TokenScope is one Python package with no runtime dependencies (standard library only, Python 3.11+). Pick the path that matches the agent you use. Every path is local: nothing is uploaded, and no model is called.

| You use | Install | First report |
| --- | --- | --- |
| Claude Code | `pipx install git+https://github.com/bdaly3412/tokenscope` | `tokenscope ingest claude-code && tokenscope profile` |
| Hermes Agent | `hermes plugins install bdaly3412/tokenscope --enable`, then restart Hermes | `hermes tokenscope profile` |
| Anything that emits OpenTelemetry GenAI spans or logs | `pipx install git+https://github.com/bdaly3412/tokenscope` | `tokenscope ingest otlp FILE` or `tokenscope otlp-receiver` |
| Your own agent or script | `pipx install git+https://github.com/bdaly3412/tokenscope` | `tokenscope record events.ndjson` ([sdk.md](sdk.md)) |
| Just looking | `pipx install git+https://github.com/bdaly3412/tokenscope` | `tokenscope demo --out ts-demo && tokenscope profile --home ts-demo` |

`uv tool install git+https://github.com/bdaly3412/tokenscope` and `pip install git+https://github.com/bdaly3412/tokenscope` (in a virtual environment) work the same way. TokenScope is not on PyPI yet. These commands install the latest `main`; to pin a version, add `@<tag-or-full-commit-SHA>` (for example `pipx install git+https://github.com/bdaly3412/tokenscope@<tag-or-full-SHA>`).

## Check it works

```bash
tokenscope --help                 # lists the commands
tokenscope demo --out ts-demo     # synthetic data, clearly labelled
tokenscope profile --home ts-demo # the profiler report on that data
```

If those three work, the install is fine. Real data comes next.

## Claude Code

TokenScope reads the transcripts Claude Code already writes under `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`). It copies only usage metadata (model, token counts, timestamps, session id) into its own ledger, and reads tool-result sizes at report time without storing them.

```bash
tokenscope ingest claude-code --dry-run   # counts only: files, calls, duplicates, skipped
tokenscope ingest claude-code             # write usage rows (safe to re-run: duplicates are skipped)
tokenscope profile                        # where the context went, top consumers, inefficient sessions
tokenscope waste --source claude-code     # repeated Read calls, oversized tool results
tokenscope tools --source claude-code     # result size and re-read cost per tool / MCP server
```

Details, the field mapping and what it cannot see: [claude-code.md](claude-code.md).

## Hermes Agent

You need Hermes Agent v1.0 or newer and Git.

```bash
hermes plugins install bdaly3412/tokenscope --enable
hermes gateway restart          # or close and reopen Hermes
```

Make one chat request, then:

```bash
hermes tokenscope status        # ledger found, rows written, nothing dropped
hermes tokenscope profile       # the profiler report
```

The plugin records each model call through Hermes' usage hooks, in every profile where it is enabled. Other options:

| Goal | Command |
| --- | --- |
| Try it on one profile first | `hermes -p <profile> plugins install bdaly3412/tokenscope --enable` |
| Pin an exact version | `hermes plugins install bdaly3412/tokenscope --ref <full 40-character commit SHA> --enable` |
| Install from your own clone | `git clone https://github.com/bdaly3412/tokenscope "<hermes home>/plugins/tokenscope"`, then `hermes plugins adopt tokenscope` and `hermes plugins enable tokenscope` |

`<hermes home>` is `%LOCALAPPDATA%\hermes` on Windows and `~/.hermes` on Linux and macOS, unless `HERMES_HOME` is set. Every CLI command accepts `--home <path>` to point elsewhere.

Dashboard tab: run `hermes dashboard` and open **TokenScope**. Desktop app: **Capabilities → Plugins → TokenScope**.

## OpenTelemetry

If your agent already exports OpenTelemetry (for example Claude Code with `CLAUDE_CODE_ENABLE_TELEMETRY=1`, or any tool using the GenAI semantic conventions), TokenScope can ingest OTLP/JSON files or run a loopback-only receiver. See [otel.md](otel.md).

## Update

| Installed with | Update |
| --- | --- |
| pipx | `pipx upgrade tokenscope` (or `pipx install --force git+https://github.com/bdaly3412/tokenscope`) |
| uv | `uv tool upgrade tokenscope` |
| Hermes plugin | `hermes plugins update tokenscope`, then `hermes gateway restart` |

Ledgers live outside the code, so updates keep every row.

## Uninstall

| Installed with | Remove the code | Remove the data |
| --- | --- | --- |
| pipx / uv | `pipx uninstall tokenscope` / `uv tool uninstall tokenscope` | delete `<home>/tokenscope/` |
| Hermes plugin | `hermes plugins remove tokenscope` | delete `tokenscope/` in the Hermes home and in each `profiles/<name>/` |

`<home>` is the Hermes home above. Without Hermes the same folder is still used, created on first write: `%LOCALAPPDATA%\hermes` on Windows if that folder exists, otherwise `~/.hermes` (Linux, macOS, WSL). Set `TOKENSCOPE_HOME` or pass `--home` to put it elsewhere. Deleting the folder is a normal file delete, not secure erasure.

Something not working? [troubleshooting.md](troubleshooting.md).
