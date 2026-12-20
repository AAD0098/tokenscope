# ![TokenScope icon](docs/img/icon-96.png) TokenScope

**A local-first, open-source profiler for AI agent token usage, context waste and cache behaviour.** A token counter tells you how many tokens you used. TokenScope tells you where they went and why.

[![tests](https://github.com/bdaly3412/tokenscope/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/bdaly3412/tokenscope/actions/workflows/tests.yml) [![Release](https://img.shields.io/github/v/release/bdaly3412/tokenscope)](https://github.com/bdaly3412/tokenscope/releases/latest) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/bdaly3412/tokenscope/badge)](https://scorecard.dev/viewer/?uri=github.com/bdaly3412/tokenscope) [![Licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-blue)](LICENSE) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![Hermes v1.0+](https://img.shields.io/badge/Hermes-v1.0%2B-6b4fbb) ![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

![TokenScope: inspect, analyse, optimise](docs/img/banner.png)

| Inspect | Analyse | Optimise |
| --- | --- | --- |
| Every model call: tokens in and out, cache reads and writes, timings, context size. | Which tools flood the context, which files are re-read, which idle chats rebuild their cache. | A ranked list of what to change, how strong the evidence is, and how to check it helped. |

> **Observe-only and fully local.** It never changes a response, route or setting, makes no model calls and sends nothing off your computer: no account, API key, telemetry or dependencies. Figures are token counts and *weighted units*, a proxy and **not a bill**. TokenScope makes no dollar or savings claims.

**Works with:** [Hermes Agent](https://hermes-agent.nousresearch.com/docs) (native plugin: live recording, context alert, dashboard and desktop tabs), [Claude Code](docs/claude-code.md), [OpenAI Codex](docs/codex.md), [OpenCode](docs/opencode.md) and any agent that emits [OpenTelemetry GenAI spans](docs/otel.md), through the standalone CLI.

---

## See it

Everything below is real output from `tokenscope demo`, a built-in **synthetic** Hermes home. No personal data is shown.

### The dashboard

`tokenscope dashboard` (or the **TokenScope** tab in `hermes dashboard`) opens one local page, most urgent first: is any chat near a hand-off, what to change first, then the numbers behind it.

[![Dashboard: attention row with context status and top findings, then the overview](docs/img/dashboard-overview.png)](docs/img/dashboard-overview.png)

Click any screenshot for full size. Every finding explains itself: the rule, the evidence, other possible causes, the trade-offs, how to check that a change worked, and where the finding stops being reliable.

[![Dashboard: a finding opened with Why am I seeing this?](docs/img/dashboard-finding.png)](docs/img/dashboard-finding.png)

Daily usage, the leading agents and models, and the heaviest sessions. Days before your ledger starts are drawn as gaps, never as zero.

[![Dashboard: usage per day, leading agents and models, heaviest sessions](docs/img/dashboard-usage.png)](docs/img/dashboard-usage.png)

### The terminal

![tokenscope profile on the synthetic demo home](docs/img/demo.svg)

*`tokenscope profile`, truncated to fit.*

---

## Install

Pick the line that matches you.

| You use | Install | What you get |
| --- | --- | --- |
| **Hermes Agent** | `hermes plugins install bdaly3412/tokenscope --enable` | Live recording of every model call, the context alert, the dashboard and desktop tabs, `hermes tokenscope …` |
| **Claude Code**, Codex, or nothing yet | `uv tool install tokenscope-ai` (or `pipx install tokenscope-ai`) | The `tokenscope` CLI and standalone dashboard: reports from Claude Code and Codex transcripts, OTLP files and the synthetic demo |
| **A clone, to contribute** | see [Development](#development) | Both of the above, from source |

The Python package is **`tokenscope-ai`** ([PyPI](https://pypi.org/project/tokenscope-ai/)), because `tokenscope` on PyPI is an unrelated project. The command, the import (`import tokenscope`) and the Hermes plugin are all `tokenscope`.

### Hermes Agent

Needs Hermes v1.0 or newer and Git. Install, restart the gateway (`hermes gateway restart`, or close and reopen Hermes), make one chat request, then check it is recording:

```bash
hermes tokenscope status      # ledger found, rows written, nothing dropped
hermes tokenscope today       # your first report
```

Then open the dashboard: run `hermes dashboard` and click the **TokenScope** tab, or in the desktop app go to **Capabilities → Plugins** and switch **TokenScope** on (it takes effect immediately).

Only Hermes gives you live recording, the context alert, cache-bust analysis and the two tabs. Everything that reads a ledger or a transcript (`today`, `profile`, `tools`, `waste`, `report`, `export`, …) works in both.

### Claude Code, Codex and everything else

```bash
tokenscope --version
tokenscope init                     # finds Claude Code, Codex, OpenCode and Hermes data, ingests it read-only, shows the top finding
tokenscope today                    # your first report
tokenscope dashboard                # one local page over every ledger; loopback only, read-only
```

`init` reads transcripts read-only and stores usage rows only. See the [quick start](docs/quickstart.md) and the [standalone dashboard](docs/dashboard-standalone.md): one local page on `127.0.0.1` over every ledger (Hermes profiles, Claude Code, Codex and SDK agents), read-only, with a per-run token in the URL.

Also available: `claude mcp add tokenscope -- tokenscope mcp` lets your agent ask TokenScope about your usage through six read-only tools (aggregates only, no prompts or paths), and `tokenscope statusline --print-config` prints a Claude Code status-line setting. See [docs/mcp.md](docs/mcp.md) and [docs/statusline.md](docs/statusline.md).

### Try it in a minute, without any agent installed

```bash
tokenscope demo --out demo          # writes a clearly synthetic Hermes home
tokenscope optimise --home demo     # what to change, why, and how to verify it
tokenscope dashboard --home demo    # the screenshots above, live
```

### Update, pin, remove

```bash
hermes plugins update tokenscope
hermes plugins disable tokenscope     # stop recording, keep everything
hermes plugins remove tokenscope      # remove the plugin
```

Updating replaces only the plugin code. Your ledgers live in each profile's `tokenscope/` folder, outside the plugin, and the new version opens them in place. Restart the gateway afterwards. Removing the plugin keeps your data; to delete it too, remove the `tokenscope/` folder in your Hermes home and in each `profiles/<name>/` folder.

| Goal | Command |
| --- | --- |
| Try it on one profile first | `hermes -p <profile> plugins install bdaly3412/tokenscope --enable` |
| Pin an exact version | `hermes plugins install bdaly3412/tokenscope --ref <full 40-character commit SHA> --enable` |
| Install from your own clone | `git clone https://github.com/bdaly3412/tokenscope "<hermes home>/plugins/tokenscope"`, then `hermes plugins adopt tokenscope` and `hermes plugins enable tokenscope` |
| CLI from the GitHub tag | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` |
| CLI only, latest `main` | `uv tool install git+https://github.com/bdaly3412/tokenscope` (or `pipx install git+…`) |
| Claude Code and Codex plugins | `claude plugin marketplace add bdaly3412/tokenscope`, then `claude plugin install tokenscope@tokenscope` (Codex: `codex plugin marketplace add bdaly3412/tokenscope`, then `codex plugin add tokenscope@tokenscope`). They refresh your ledger in the background after sessions and add usage, context-waste, optimise and dashboard skills. They need the CLI above. See [docs/plugins.md](docs/plugins.md). |

`<hermes home>` is `%LOCALAPPDATA%\hermes` on Windows and `~/.hermes` on Linux and macOS, unless you set `HERMES_HOME`. If `hermes plugins show tokenscope` says `Source: user` (a copied folder), or you pinned `--ref`, `update` does not apply: remove the plugin and install again. Your ledgers stay.

---

## How it works

![Hermes model calls feed TokenScope's observer through usage hooks; it writes a per-profile SQLite ledger that the CLI, dashboard, desktop tab and context alert read](docs/img/how-it-works.svg)

1. **Observe.** After each model request, Hermes calls TokenScope's hooks. The plugin copies only the metadata (model, token counts, timings, session and profile) onto a queue and returns at once, so the chat never waits on it.
2. **Record.** A background writer saves each row to `<profile>/tokenscope/ledger.sqlite3`. A missing usage field is stored as *unknown*, never as zero.
3. **Report.** The CLI, the dashboard and the desktop tab all read the ledgers read-only.
4. **Nudge (optional).** When your main chat's context gets large, TokenScope adds a short note asking the agent to tell you and to write a handoff, so you can continue in a fresh chat.

---

## What it answers

- Which tools flood the context with output that gets re-read on every later turn?
- Which files are read again and again, and which sessions keep rebuilding their prompt cache after sitting idle?
- How full is the current chat, and is it time to hand off to a fresh one?
- What does a verified, finished task cost in tokens, as opposed to a call?

`tokenscope optimise` ranks a handful of findings: long sessions above the hand-off threshold, tool output that keeps being re-sent, broken prompt caches and failing calls. Each finding says how strong its evidence is (observed, inferred, simulated or verified), what might help, what could go wrong, and how to test the change on your own tasks. Sizes are never added into a savings figure. When the data cannot support a change, for example a model switch with no recorded outcomes, it says so instead of guessing. [How it decides](docs/recommendations.md).

### Everyday commands

All commands are read-only and cover every profile. In Hermes they are `hermes tokenscope <command>`; standalone they are `tokenscope <command>`. Add `--json` for machine-readable output or `--profile <name>` to narrow to one profile.

| Command | Answers |
| --- | --- |
| `today` / `week` | One-screen summary: model, profile and project mix, waste, and the **first thing to change** |
| `context` | How full is the latest chat, and is it time to hand off? |
| `tools` | Which tools and MCP servers return the biggest results, and how much they are re-read |
| `waste` | Repeated file reads, oversized results, caches rebuilt after idle gaps |
| `models` / `sessions` / `projects` | Where usage goes by model, session (`--tree` for delegation trees) and project folder |
| `trend` / `anomalies` | Daily usage with a sparkline, and days or sessions unusual compared with your baseline |
| `optimise` | Ranked findings with evidence, trade-offs and how to verify each |
| `report --out FILE` | One self-contained, offline HTML report (no JavaScript, no external requests) |
| `export --format csv\|jsonl\|otlp-json` | Offline export of ledger rows (ids hashed by default) |
| `status` / `doctor` | Is the ledger healthy? Any rows dropped? |

That is the short list. There are commands for [outcomes and budget gates](docs/outcomes.md), [regression evals](docs/eval.md), [cost-per-success](docs/outcomes.md), [counterfactual and routing what-ifs](docs/counterfactual.md), [cache simulation](docs/cache-sim.md), [latency](docs/latency.md), an [MCP server](docs/mcp.md) and more: see the **[full command reference](docs/commands.md)**.

Example output (from the test fixture, not real usage):

```text
$ hermes tokenscope week
tokenscope week: last 7d, 4 calls, 191,550 weighted units (proxy, not billing), no previous period
profile: coder 68%, default 32%
project: proj 68%, no project (home folder) 32%
tool re-read (est. tokens): mcp:cce 25,000, read_file 500
waste:   results_over_20k_tokens x1 = 25,000 tokens
FIRST: results over 20k tokens (25,000 tokens, worst: mcp:cce): limit/paginate output (head, grep, offsets) before it enters context
```

---

## The context alert

When your main chat (the `default` profile, not delegated children or cron jobs) gets large, TokenScope adds one short note to your next message, asking the agent to tell you and to write a handoff file. Each level fires at most once per chat. The note is never added to the system prompt, so the prompt cache stays intact.

| Level | Default trigger | What happens |
| --- | --- | --- |
| soon | prompt ≥ 120K tokens | The agent tells you and writes `.hermes-handoff/LATEST.md` in the chat's folder |
| now | prompt ≥ 150K tokens | The same, more urgently |
| idle | resumed after more than 1 hour with ≥ 60K tokens | Tells you the cache was rebuilt, so the whole context was paid for again |

> **Disclosure.** The default alert is not limited to local interactive sessions. It applies to any main chat of the `default` profile except `cron` and `batch` runs, so a chat that arrives through a **gateway** (a messaging platform) gets the same note too, and the model may be asked to write `LATEST.md` in the folder that gateway chat runs in. Run `hermes tokenscope alert off` if you do not want that.

```bash
hermes tokenscope alert status
hermes tokenscope alert off                                       # or: on
hermes tokenscope alert --cap 200000 --soon 150000 --now 180000   # fit your model's context window
hermes tokenscope alert on --auto-file on   # also save a git-facts file at 'now' (off by default)
```

These commands write only `<hermes home>/tokenscope/alert-settings.json` and never touch `config.yaml`. The meters on the dashboard and the desktop tab use the same `--cap`. Details: [docs/context-alert.md](docs/context-alert.md).

---

## Let your agent install it

Paste into a Hermes chat:

```text
Install the TokenScope plugin: run `hermes plugins install bdaly3412/tokenscope --enable`,
then tell me to restart Hermes. After the restart, run `hermes tokenscope status` and `hermes tokenscope today`
and summarise what is using the most tokens. When a TokenScope context note appears, tell me and write the
handoff it asks for.
```

TokenScope records **what goes through Hermes**, whichever provider Hermes routes to. It does not see sessions you run directly in the Claude Code or Codex apps (use `tokenscope ingest` for those). Prompts for Claude Code, Codex, Cursor, Windsurf, Aider and Gemini CLI, plus a `SOUL.md` / `AGENTS.md` snippet that makes the reports part of your agent's habits, are in **[docs/agent-setup.md](docs/agent-setup.md)**.

---

## Privacy and security

- **Local only.** Data lives in SQLite files under your Hermes home. TokenScope makes no outbound network connections and sends no telemetry. The only listeners are ones you start yourself, on loopback only: `tokenscope dashboard` and the opt-in `tokenscope otlp-receiver`.
- **Metadata, not content.** It stores model names, token counts, timings, profile names and session ids, never prompts, responses or credentials. Tool-result *sizes* are measured by opening Hermes' own `state.db` read-only; the text is compared in memory and never copied into the ledger.
- **What it reads outside its own folder, read-only.** Hermes' `state.db` and session files (reports), and Claude Code transcripts under `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`) only when you run `ingest claude-code` or pass `--source claude-code`. It never reads `.env`, `auth.json` or any credential store.
- **Listens, never steers.** It writes its own ledger and settings in `tokenscope/` folders, and handoff files in the chat's `.hermes-handoff/` folder when an alert fires (that folder is added to the clone's local `.git/info/exclude`, so it is never committed). The handoff helper reads `.git/HEAD` and refs as plain files and never runs `git`, so a repo's hooks or config cannot execute through it.
- **Commands it runs for you.** `outcome run`, `eval run` and `compress-experiment run` execute the commands you give them, with your environment, so they can call models and spend quota (`compress-experiment run` refuses without `--confirm-spend` when a task calls a model). They never inherit Hermes' `HERMES_YOLO_MODE`, so a Hermes they start still asks for approval. Nothing else spawns a process.
- **Background work.** One in-process writer thread that stops when Hermes unloads the plugin. No process outlives Hermes.
- **Bounded.** Each ledger has a 64 MiB disk budget and keeps seven days of rows by default. If the queue fills, rows are dropped and counted, so a chat is never blocked.
- Treat ledgers and `--json` exports as private: ids, model names and timings still reveal how you work.

The full list is in [SECURITY.md](SECURITY.md) and the [threat model](docs/threat-model.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `tokenscope: no ledger under … yet` | Nothing has been recorded. Check that `hermes plugins list` shows TokenScope enabled, restart Hermes, then make one request. |
| `hermes tokenscope` is an unknown command | The plugin isn't enabled for this profile: run `hermes plugins enable tokenscope`. |
| No TokenScope tab in the dashboard | Restart `hermes dashboard` after installing. |
| No tab in the desktop app | Switch TokenScope on under **Capabilities → Plugins**. |
| Context meter over 100% | The chat is past your `--cap`. Models with large windows pass the 160K default; set yours with `hermes tokenscope alert --cap <tokens>`. |
| Leave a profile out of reports | Create an empty file at `profiles/<name>/tokenscope/exclude`. |
| Problems after a Hermes update | Run `hermes plugins doctor tokenscope`. |

---

## What has been verified

- A live pilot over three days of real work captured **2,214 of 2,214** Hermes-accounted model calls, with 0.00% token error ([report](docs/pilot-report.md)).
- Observer latency on a loopback fixture: median change +0.28% (95% interval −0.30% to +1.57%) on an idle host.
- v0.2.0 was tested against installed Hermes v1.0 on Windows: `plugins validate`, `doctor`, `adopt`, named-profile switching and the full host test suite. The Linux and macOS paths are coded and unit-tested but have not been run against a live Hermes yet.

Not established: provider billing accuracy, account quota, and calls that bypass Hermes' hooks. The full evidence table and limitations are in [docs/evidence.md](docs/evidence.md); every other document is listed in the [docs index](docs/README.md).

## Development

```bash
git clone https://github.com/bdaly3412/tokenscope && cd tokenscope
python -m pytest -q                      # needs pytest; dashboard tests also use fastapi and httpx
hermes plugins validate .                # the same check the plugin catalog runs
```

Installed-host tests skip unless `TOKENSCOPE_HERMES_SOURCE` and `TOKENSCOPE_HERMES_PYTHON` are set. Layout: `__init__.py` and `plugin.yaml` (the Hermes plugin entry), `tokenscope/` (core, CLI, reports, standalone dashboard), `dashboard/` (Hermes dashboard tab), `desktop/` (desktop-app tab), `docs/`, `tests/`, `benchmarks/`. Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Changes: [CHANGELOG.md](CHANGELOG.md). Direction: [ROADMAP.md](ROADMAP.md).

## Licence

[Apache License 2.0](LICENSE).

---

![TokenScope](docs/img/logo.png)
