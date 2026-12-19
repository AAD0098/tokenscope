# Install

TokenScope is one Python package with no runtime dependencies (standard library only, Python 3.11+). Pick the path that matches the agent you use. Every path is local: nothing is uploaded, and no model is called.

| You use | Install | First report |
| --- | --- | --- |
| Claude Code | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` | `tokenscope ingest claude-code && tokenscope profile` |
| Hermes Agent | `hermes plugins install bdaly3412/tokenscope --enable`, then restart Hermes | `hermes tokenscope profile` |
| Anything that emits OpenTelemetry GenAI spans or logs | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` | `tokenscope ingest otlp FILE` or `tokenscope otlp-receiver` |
| Your own agent or script | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` | `tokenscope record events.ndjson` ([sdk.md](sdk.md)) |
| Just looking | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` | `tokenscope demo --out ts-demo && tokenscope profile --home ts-demo` |

`pipx install` and `pip install` (in a virtual environment) take the same argument. The Python distribution is named `tokenscope-ai` (`tokenscope` on PyPI is an unrelated project), so that is the name to upgrade or uninstall; the command and the import stay `tokenscope`. Drop `@v0.10.0` to install the latest `main`, or use a full commit SHA to pin exactly.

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
| uv | `uv tool install --force git+https://github.com/bdaly3412/tokenscope@<new tag>` |
| pipx | `pipx install --force git+https://github.com/bdaly3412/tokenscope@<new tag>` |
| Hermes plugin | `hermes plugins update tokenscope`, then `hermes gateway restart` |

Ledgers live outside the code, so updates keep every row. A pipx or uv install made before 0.8.1 is registered as `tokenscope`; remove it with `pipx uninstall tokenscope` / `uv tool uninstall tokenscope` before installing 0.8.1 or later.

## Uninstall

| Installed with | Remove the code | Remove the data |
| --- | --- | --- |
| pipx / uv | `pipx uninstall tokenscope-ai` / `uv tool uninstall tokenscope-ai` | delete `<home>/tokenscope/` |
| Hermes plugin | `hermes plugins remove tokenscope` | delete `tokenscope/` in the Hermes home and in each `profiles/<name>/` |

`<home>` is the Hermes home above. Without Hermes the same folder is still used, created on first write: `%LOCALAPPDATA%\hermes` on Windows if that folder exists, otherwise `~/.hermes` (Linux, macOS, WSL). Set `TOKENSCOPE_HOME` or pass `--home` to put it elsewhere. Deleting the folder is a normal file delete, not secure erasure.

Something not working? [troubleshooting.md](troubleshooting.md).
