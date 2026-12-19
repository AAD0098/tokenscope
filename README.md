# TokenScope

**A local-first, open-source profiler for AI agent token usage, context waste and cache behaviour.** A token counter tells you how many tokens you used. TokenScope tells you where they went and why:

- Which tools flood the context with output that gets re-read on every later turn?
- Which files are read again and again, and which sessions keep rebuilding their prompt cache after sitting idle?
- How full is the current chat, and is it time to hand off to a fresh one?
- What does a verified, finished task cost in tokens, as opposed to a call?

**Supported agents:** [Hermes Agent](https://hermes-agent.nousresearch.com/docs) natively, as a plugin with live recording, a context alert and dashboard and desktop tabs. [Claude Code](docs/claude-code.md), [OpenAI Codex](docs/codex.md) (`tokenscope ingest codex`) and any agent that emits [OpenTelemetry GenAI spans](docs/otel.md) through the standalone CLI, which reads their local transcripts or OTLP files.

It is **observe-only**. It never changes a response, a route or a setting, it makes no model calls, and nothing leaves your computer. The one thing it adds is an optional short note to your message when a chat gets very large (see [the context alert](#the-context-alert)).

> Figures are token counts and *weighted units* as Hermes reports them: a proxy, not a bill. TokenScope makes no dollar or savings claims.

![tokenscope profile on the synthetic demo home](docs/img/demo.svg)

*Real output (truncated to fit) of `tokenscope demo` and `tokenscope profile` on the built-in synthetic home (no personal data).*

[![tests](https://github.com/bdaly3412/tokenscope/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/bdaly3412/tokenscope/actions/workflows/tests.yml) [![Release](https://img.shields.io/github/v/release/bdaly3412/tokenscope)](https://github.com/bdaly3412/tokenscope/releases/latest) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/bdaly3412/tokenscope/badge)](https://scorecard.dev/viewer/?uri=github.com/bdaly3412/tokenscope) [![Licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-blue)](LICENSE) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue) ![Hermes v1.0+](https://img.shields.io/badge/Hermes-v1.0%2B-6b4fbb) ![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

---

## How it works

```mermaid
flowchart LR
    subgraph H["Hermes Agent (your machine)"]
        A["Your chats<br/>CLI · desktop · gateway"] --> B["Model calls"]
        B -- "usage hooks<br/>(metadata only)" --> O["TokenScope observer<br/>non-blocking queue"]
    end
    O --> L[("ledger.sqlite3<br/>one per profile")]
    L --> C["hermes tokenscope …<br/>CLI reports"]
    L --> D["Dashboard tab<br/>hermes dashboard"]
    L --> E["Desktop app tab"]
    L --> F["Context alert<br/>note in your main chat"]
    F -. "suggests a handoff<br/>at 120K / 150K tokens" .-> A
```

1. **Observe.** After each model request, Hermes calls TokenScope's hooks. The plugin copies only the metadata (model, token counts, timings, session and profile) onto a queue and returns at once, so the chat never waits on it.
2. **Record.** A background writer saves each row to `<profile>/tokenscope/ledger.sqlite3`. A missing usage field is stored as *unknown*, never as zero.
3. **Report.** The CLI, the dashboard tab and the desktop tab all read the ledgers read-only.
4. **Nudge (optional).** When your main chat's context gets large, TokenScope adds a short note asking the agent to tell you and to write a handoff, so you can continue in a fresh chat.

---

## Install

Pick the line that matches you. Everything runs on your machine with the Python standard library only: no account, no API key, no telemetry.

| You use | Install | What you get |
| --- | --- | --- |
| **Hermes Agent** | `hermes plugins install bdaly3412/tokenscope --enable` | Live recording of every model call, the context alert, the dashboard and desktop tabs, `hermes tokenscope …` |
| **Claude Code**, or nothing yet | `uv tool install git+https://github.com/bdaly3412/tokenscope@v0.10.0` (or the same with `pipx install`) | The `tokenscope` CLI: reports from Claude Code transcripts, OTLP files and the synthetic demo |
| **A clone, to contribute** | see [Development](#development) | Both of the above, from source |

The Python distribution is named **`tokenscope-ai`**, because `tokenscope` on PyPI is an unrelated project. The command, the import (`import tokenscope`) and the Hermes plugin are all `tokenscope`.

**On PyPI:** `tokenscope-ai` is published at <https://pypi.org/project/tokenscope-ai/>, so `uv tool install tokenscope-ai` (or `pipx install tokenscope-ai`, or `pip install tokenscope-ai`) installs the same `tokenscope` CLI as the GitHub tag. Only the Hermes plugin needs the `hermes plugins install` line above.

**Quick start:** after installing, run `tokenscope init`. It finds your Claude Code, Codex and Hermes data, ingests it (read-only) and says what to run next. See [docs/quickstart.md](docs/quickstart.md).

**Try it in a minute, without any agent installed:**

```bash
tokenscope demo --out demo          # writes a clearly synthetic Hermes home (no personal data)
tokenscope optimise --home demo     # what to change, why, and how to verify it
tokenscope profile --home demo      # where the context went, repeated reads, idle cache rebuilds
```

**Find where your agents spend context, understand why, and how to check whether a change helps.** `tokenscope optimise` ranks a handful of findings: long sessions above the hand-off threshold, tool output that keeps being re-sent, broken prompt caches, and failing calls. Each finding says how strong its evidence is (observed, inferred, simulated or verified), what might help, what could go wrong, and how to test the change on your own tasks. Sizes are never added into a savings figure. When the data cannot support a change, for example a model switch with no recorded outcomes, it says so instead of guessing. [How it decides](docs/recommendations.md).

**Hermes Agent** (v1.0 or newer, plus Git). Restart the gateway after installing (`hermes gateway restart`, or close and reopen Hermes), make one chat request, then check it is recording:

```bash
hermes tokenscope status      # ledger found, rows written, nothing dropped
hermes tokenscope today       # your first report
```

**Standalone CLI** (Python 3.11 or newer). Check the install, then read your Claude Code usage:

```bash
tokenscope --version
tokenscope ingest claude-code       # reads ~/.claude/projects read-only, records usage rows only
tokenscope today
```

**Claude Code and Codex plugins** (unreleased, see [docs/plugins.md](docs/plugins.md)): `claude plugin marketplace add bdaly3412/tokenscope` then `claude plugin install tokenscope@tokenscope`, or `codex plugin marketplace add bdaly3412/tokenscope` then `codex plugin add tokenscope@tokenscope`. They refresh your ledger in the background after sessions and add usage, context-waste, optimise and dashboard skills. They need the CLI above.

Hermes-only: live recording, the context alert, cache-bust analysis and the dashboard and desktop tabs. Everything that reads a ledger or a transcript (`today`, `profile`, `tools`, `waste`, `report`, `export`, …) works in both.

<details>
<summary><b>Other ways to install</b></summary>

| Goal | Command |
| --- | --- |
| Try it on one profile first | `hermes -p <profile> plugins install bdaly3412/tokenscope --enable` |
| Pin an exact version | `hermes plugins install bdaly3412/tokenscope --ref <full 40-character commit SHA> --enable` |
| Install from your own clone | `git clone https://github.com/bdaly3412/tokenscope "<hermes home>/plugins/tokenscope"`, then `hermes plugins adopt tokenscope` and `hermes plugins enable tokenscope` |
| CLI only, latest `main` | `uv tool install git+https://github.com/bdaly3412/tokenscope` (or `pipx install git+…`) |

To find the SHA of the current release: `git ls-remote https://github.com/bdaly3412/tokenscope main`.

`<hermes home>` is `%LOCALAPPDATA%\hermes` on Windows and `~/.hermes` on Linux and macOS, unless you set `HERMES_HOME`. The CLI finds it the same way; pass `--home <path>` to override.
</details>

### Turn on the tabs

- **Dashboard:** run `hermes dashboard` and open the **TokenScope** tab.
- **Standalone dashboard (no Hermes needed):** run `tokenscope dashboard`. It serves one local page, on `127.0.0.1` only, over every ledger: Hermes profiles, Claude Code, Codex and SDK agents. Read-only, with a per-run token in the URL. See [docs/dashboard-standalone.md](docs/dashboard-standalone.md).
- **MCP server and status line (unreleased):** `claude mcp add tokenscope -- tokenscope mcp` lets your agent ask TokenScope about your usage through six read-only tools (aggregates only, no prompts or paths). `tokenscope statusline --print-config` prints a Claude Code status-line setting. See [docs/mcp.md](docs/mcp.md) and [docs/statusline.md](docs/statusline.md).
- **Desktop app:** open **Capabilities → Plugins**, find **TokenScope** and switch it on if it is off. The change takes effect immediately.

### Update and remove

```bash
hermes plugins update tokenscope
hermes plugins disable tokenscope     # stop recording, keep everything
hermes plugins remove tokenscope      # remove the plugin
```

Updating replaces only the plugin code. Your ledgers live in each profile's `tokenscope/` folder, outside the plugin, and the new version opens them in place: every row, counter and task binding is kept. Restart the gateway afterwards (`hermes gateway restart`).

`update` works only for installs Hermes tracks. If `hermes plugins show tokenscope` says `Source: user` (a copied folder), or you pinned `--ref`, run `hermes plugins remove tokenscope` and then the install command again. Your ledgers stay.

Removing the plugin keeps your data. To delete it too, remove the `tokenscope/` folder inside your Hermes home and inside each `profiles/<name>/` folder.

---

## Everyday commands

All commands are read-only and cover every profile. Add `--json` for machine-readable output, or `--profile <name>` to narrow to one profile.

| Command | Answers |
| --- | --- |
| `hermes tokenscope today` / `week` | One-screen summary: model, profile and project mix, waste, and the **first thing to change** |
| `hermes tokenscope context` | How full is the latest chat, and is it time to hand off? |
| `hermes tokenscope tools` | Which tools and MCP servers return the biggest results, and how much they are re-read |
| `hermes tokenscope projects` | Usage per project folder and per delegated child agent |
| `hermes tokenscope waste` | Repeated file reads, oversized results, caches rebuilt after idle gaps |
| `hermes tokenscope models` | Per-model calls, tokens, cache-read share, weighted share and latency |
| `hermes tokenscope sessions` | Top sessions by weighted units (`--top`, `--tree` for delegation trees) |
| `hermes tokenscope trend` | Daily calls and weighted units with a sparkline (`--days`, `--local`) |
| `hermes tokenscope anomalies` | Days and sessions unusual compared with your recent baseline (median/MAD score; `--seasonal` weekday baseline, `--by-project` with per-project thresholds, `--outcomes` pass rate on flagged days, `--fail-on-anomaly` for cron; [docs/anomalies.md](docs/anomalies.md)) |
| `hermes tokenscope latency` | Time to first chunk, output tokens/s and duration per model, with weighted units per call; retried and untimed calls counted apart ([docs/latency.md](docs/latency.md)) |
| `hermes tokenscope windows` | Use in rolling 5-hour and weekly windows, against limits if you set them |
| `hermes tokenscope export --format csv\|jsonl\|otlp-json` | Offline export of ledger rows (ids hashed by default; OTLP spans follow the OTel GenAI conventions, see [docs/export.md](docs/export.md)) |
| `tokenscope record [FILE]` | Record `tokenscope.usage.v1` events from any agent (NDJSON) into a per-agent ledger shown as `agent:<name>` in reports; Python API `tokenscope.sdk` ([docs/sdk.md](docs/sdk.md)) |
| `tokenscope ingest otlp [FILE]`, `tokenscope otlp-receiver` | Ingest OTLP/JSON GenAI spans or Claude Code `api_request`/`api_error` log events into an agent ledger (`agent:<name>`); the opt-in receiver listens on loopback only, JSON only ([docs/otel.md](docs/otel.md)) |
| `hermes tokenscope report --out FILE` | One self-contained, offline HTML report: daily chart, models, top sessions, projects. No JavaScript or external requests; ids and project names hidden by default ([docs/report.md](docs/report.md)) |
| `hermes tokenscope outcome record\|run` | Record a task outcome (pass/fail, optional 0..1 score, kind, labels) in a local store, or run a command and record its exit code ([docs/outcomes.md](docs/outcomes.md)) |
| `hermes tokenscope check` | Budget gate for CI/cron: exits 1 on a breach of your limits, 4 on unknown with `--strict` ([docs/outcomes.md](docs/outcomes.md)) |
| `hermes tokenscope budgets suggest\|show` | Propose a `budgets.json` for `check` from your own history (`--write` is the only write, never overwrites without `--force`), or show the current one ([docs/outcomes.md](docs/outcomes.md)) |
| `hermes tokenscope outcomes` | Join pass/fail results (JSONL, JUnit, promptfoo, or the outcome store) to weighted cost per verified success and per quality point, with intervals and sample sizes; `--group-by model\|profile\|kind\|label:KEY` |
| `hermes tokenscope eval run\|compare\|list` | Run a task suite against one configuration, then compare two runs on pass rate, cost, wall time and TTFC with intervals; exits 1 on regression, 4 on inconclusive with `--strict` ([docs/eval.md](docs/eval.md)) |
| `hermes tokenscope compress-experiment plan\|run\|report\|list` | Run one task suite under several context-compression arms, paired and order-balanced, and report quality and cost per task type against a baseline arm; `run` spends model quota and needs `--confirm-spend` ([docs/compress-experiment.md](docs/compress-experiment.md)) |
| `hermes tokenscope counterfactual [--to M] [--from M] [--strata KEY]` | Estimate what recorded tasks would have cost on another model, with the target's observed pass rate beside it; cost bands, break-even pass rate, confounds listed; offline, a bounded estimate ([docs/counterfactual.md](docs/counterfactual.md)) |
| `hermes tokenscope route simulate POLICY.json` | Replay recorded calls through a JSON routing policy (only pre-call information allowed); cost change in weighted units with a cache switch penalty, quality evidence and a verified/not-verified gate; never routes anything ([docs/routing.md](docs/routing.md)) |
| `hermes tokenscope route recommend --quality-target P` | Search for a routing policy (pre-call rules, greedy) that lowers simulated cost while each target model's recorded quality clears P; labelled in-sample unless `--holdout-days`; `--write FILE` saves a policy `route simulate` accepts; never routes anything ([docs/routing.md](docs/routing.md#route-recommend)) |
| `hermes tokenscope cache-sim [--thresholds LIST] [--ttl-hours H] [--json]` | Measure how much recorded traffic is redundant and what a semantic cache would have saved net of estimated wrong hits; follow-ups, tool-dependent and mutable turns excluded by default and counted; text never printed; builds no cache ([docs/cache-sim.md](docs/cache-sim.md)) |
| `hermes tokenscope status` / `doctor` | Is the ledger healthy? Any rows dropped? |
| `hermes tokenscope help` | Everything else (experiments, what-if simulation, pilot check) |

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

### The context alert

> **Disclosure.** The default alert is not limited to local interactive sessions. It applies to any main chat of the `default` profile except `cron` and `batch` runs, so a chat that arrives through a **gateway** (a messaging platform) gets the same note too, and the model may be asked to write `LATEST.md` in the folder that gateway chat runs in. Run `hermes tokenscope alert off` if you do not want that.

When the main chat (the `default` profile, not delegated children or cron jobs) gets large, TokenScope adds one short note to your next message, asking the agent to tell you and to write a handoff file. Each level fires at most once per chat. The note is never added to the system prompt, so the prompt cache stays intact.

| Level | Default trigger | What happens |
| --- | --- | --- |
| soon | prompt ≥ 120K tokens | The agent tells you and writes `.hermes-handoff/LATEST.md` in the chat's folder |
| now | prompt ≥ 150K tokens | The same, more urgently |
| idle | resumed after more than 1 hour with ≥ 60K tokens | Tells you the cache was rebuilt, so the whole context was paid for again |

```bash
hermes tokenscope alert status
hermes tokenscope alert off                                       # or: on
hermes tokenscope alert --cap 200000 --soon 150000 --now 180000   # fit your model's context window
hermes tokenscope alert on --auto-file on   # also save a git-facts file at 'now' (off by default)
```

These commands write only `<hermes home>/tokenscope/alert-settings.json` and never touch `config.yaml`. The meters on the dashboard and the desktop tab use the same `--cap`. Details: [docs/context-alert.md](docs/context-alert.md).

---

## Set up with your agent

TokenScope records **what goes through Hermes**, whichever provider Hermes routes to: Claude via a subscription or the API, Codex/OpenAI, OpenRouter, local models and so on. It does **not** see sessions you run directly in the Claude Code or Codex apps, because those bypass Hermes. Any coding agent can still install TokenScope for you and read its reports.

<details open>
<summary><b>Hermes Agent</b></summary>

Paste into a Hermes chat:

```text
Install the TokenScope plugin: run `hermes plugins install bdaly3412/tokenscope --enable`,
then tell me to restart Hermes. After the restart, run `hermes tokenscope status` and `hermes tokenscope today`
and summarise what is using the most tokens. When a TokenScope context note appears, tell me and write the
handoff it asks for.
```

Hermes may ask you to approve the install. To make the reports part of its habits, add this to your profile's `SOUL.md` or the project's `AGENTS.md`:

```markdown
## Token usage
Run `hermes tokenscope today --json` when asked about usage or cost. Treat its numbers as a proxy, not billing.
Run `hermes tokenscope tools` before blaming a tool for context bloat.
```
</details>

<details>
<summary><b>Claude Code</b></summary>

In a Claude Code session on the same machine:

```text
Install the TokenScope plugin for my Hermes Agent. Run `hermes plugins install bdaly3412/tokenscope --enable`
in a terminal and show me the output. Do not edit any Hermes config files. Then tell me to restart Hermes.
```

Afterwards, add this to `CLAUDE.md` so Claude Code can check Hermes usage when you ask:

```markdown
## Hermes token usage
`hermes tokenscope today --json` (or `week`, `tools`, `projects`, `context`) prints read-only usage reports for
Hermes Agent. The numbers are a proxy, not billing. Never edit files under the Hermes home to change TokenScope;
use `hermes tokenscope alert ...` for alert settings.
```
</details>

<details>
<summary><b>OpenAI Codex CLI</b></summary>

In Codex (`codex`), with a sandbox mode that allows running commands:

```text
Run `hermes plugins install bdaly3412/tokenscope --enable` and show me the output. Do not modify any other files.
Then remind me to restart Hermes, and after that run `hermes tokenscope status`.
```

Add the same "Hermes token usage" block to your project's `AGENTS.md`, which Codex reads automatically.
</details>

<details>
<summary><b>Cursor, Windsurf, Aider, Gemini CLI and others</b></summary>

Any agent that can run a terminal command can install it:

```bash
hermes plugins install bdaly3412/tokenscope --enable
```

Then add the "Hermes token usage" block above to that agent's rules file (`.cursor/rules`, `.windsurfrules`, `CONVENTIONS.md`, `GEMINI.md` and so on). If the agent cannot run commands, run the install yourself and paste the output of `hermes tokenscope today` into the chat.
</details>

---

## Privacy and security

- **Local only.** Data lives in SQLite files under your Hermes home. TokenScope makes no outbound network connections and sends no telemetry. The only listener is the opt-in OTLP receiver (`tokenscope otlp-receiver`), which you start yourself and which binds loopback only.
- **What it reads outside its own folder, read-only.** Hermes' `state.db` and session files (reports), and Claude Code transcripts under `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`) only when you run `ingest claude-code` or pass `--source claude-code`. It never reads `.env`, `auth.json` or any credential store.
- **Commands it runs for you.** `outcome run`, `eval run` and `compress-experiment run` execute the commands you give them, with your environment, so they can call models and spend quota (`compress-experiment run` refuses without `--confirm-spend` when a task calls a model). Those commands never inherit Hermes' `HERMES_YOLO_MODE`, and a suite cannot set it, so a Hermes they start still asks for approval. The commands themselves run because you asked for them. Nothing else spawns a process.
- **Background work.** One in-process writer thread that stops when Hermes unloads the plugin. No process outlives Hermes.
- **Metadata, not content.** It stores model names, token counts, timings, profile names and session ids, never prompts, responses or credentials. Tool-result *sizes* are measured by opening Hermes' own `state.db` read-only. The text is compared in memory and never copied into the ledger.
- **Listens, never steers.** It writes its own ledger and settings in `tokenscope/` folders, and handoff files in the chat's `.hermes-handoff/` folder when an alert fires (it adds that folder to the clone's local `.git/info/exclude` so it is never committed). The full list is in [SECURITY.md](SECURITY.md).
- **Never runs your repo's code.** The handoff helper reads `.git/HEAD` and refs as plain files and never runs `git`, so a repo's hooks or config cannot execute through it.
- **Bounded.** Each ledger has a 64 MiB disk budget and keeps seven days of rows by default. If the queue fills, rows are dropped and counted, so a chat is never blocked.
- Treat ledgers and `--json` exports as private: ids, model names and timings still reveal how you work.

Threat model: [docs/threat-model.md](docs/threat-model.md). To report a vulnerability, see [SECURITY.md](SECURITY.md).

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

Installed-host tests skip unless `TOKENSCOPE_HERMES_SOURCE` and `TOKENSCOPE_HERMES_PYTHON` are set. Layout: `__init__.py` and `plugin.yaml` (the Hermes plugin entry), `tokenscope/` (core, CLI, reports), `dashboard/` (dashboard tab), `desktop/` (desktop-app tab), `docs/`, `tests/`, `benchmarks/`. Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Changes: [CHANGELOG.md](CHANGELOG.md). Direction: [ROADMAP.md](ROADMAP.md).

## Licence

[Apache License 2.0](LICENSE).
