# Command reference

Every TokenScope command. The short list is in the [README](../README.md#everyday-commands).

In Hermes the commands are `hermes tokenscope <command>`. Standalone they are `tokenscope <command>`; the rows that start with `tokenscope` (not `hermes tokenscope`) are standalone-only.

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
| `hermes tokenscope anomalies` | Days and sessions unusual compared with your recent baseline (median/MAD score; `--seasonal` weekday baseline, `--by-project` with per-project thresholds, `--outcomes` pass rate on flagged days, `--fail-on-anomaly` for cron; [docs/anomalies.md](anomalies.md)) |
| `hermes tokenscope latency` | Time to first chunk, output tokens/s and duration per model, with weighted units per call; retried and untimed calls counted apart ([docs/latency.md](latency.md)) |
| `hermes tokenscope windows` | Use in rolling 5-hour and weekly windows, against limits if you set them |
| `hermes tokenscope export --format csv\|jsonl\|otlp-json` | Offline export of ledger rows (ids hashed by default; OTLP spans follow the OTel GenAI conventions, see [docs/export.md](export.md)) |
| `tokenscope record [FILE]` | Record `tokenscope.usage.v1` events from any agent (NDJSON) into a per-agent ledger shown as `agent:<name>` in reports; Python API `tokenscope.sdk` ([docs/sdk.md](sdk.md)) |
| `tokenscope ingest otlp [FILE]`, `tokenscope otlp-receiver` | Ingest OTLP/JSON GenAI spans or Claude Code `api_request`/`api_error` log events into an agent ledger (`agent:<name>`); the opt-in receiver listens on loopback only, JSON only ([docs/otel.md](otel.md)) |
| `hermes tokenscope report --out FILE` | One self-contained, offline HTML report: daily chart, models, top sessions, projects. No JavaScript or external requests; ids and project names hidden by default ([docs/report.md](report.md)) |
| `hermes tokenscope outcome record\|run` | Record a task outcome (pass/fail, optional 0..1 score, kind, labels) in a local store, or run a command and record its exit code ([docs/outcomes.md](outcomes.md)) |
| `hermes tokenscope check` | Budget gate for CI/cron: exits 1 on a breach of your limits, 4 on unknown with `--strict` ([docs/outcomes.md](outcomes.md)) |
| `hermes tokenscope budgets suggest\|show` | Propose a `budgets.json` for `check` from your own history (`--write` is the only write, never overwrites without `--force`), or show the current one ([docs/outcomes.md](outcomes.md)) |
| `hermes tokenscope outcomes` | Join pass/fail results (JSONL, JUnit, promptfoo, or the outcome store) to weighted cost per verified success and per quality point, with intervals and sample sizes; `--group-by model\|profile\|kind\|label:KEY` |
| `hermes tokenscope eval run\|compare\|list` | Run a task suite against one configuration, then compare two runs on pass rate, cost, wall time and TTFC with intervals; exits 1 on regression, 4 on inconclusive with `--strict` ([docs/eval.md](eval.md)) |
| `hermes tokenscope compress-experiment plan\|run\|report\|list` | Run one task suite under several context-compression arms, paired and order-balanced, and report quality and cost per task type against a baseline arm; `run` spends model quota and needs `--confirm-spend` ([docs/compress-experiment.md](compress-experiment.md)) |
| `hermes tokenscope counterfactual [--to M] [--from M] [--strata KEY]` | Estimate what recorded tasks would have cost on another model, with the target's observed pass rate beside it; cost bands, break-even pass rate, confounds listed; offline, a bounded estimate ([docs/counterfactual.md](counterfactual.md)) |
| `hermes tokenscope route simulate POLICY.json` | Replay recorded calls through a JSON routing policy (only pre-call information allowed); cost change in weighted units with a cache switch penalty, quality evidence and a verified/not-verified gate; never routes anything ([docs/routing.md](routing.md)) |
| `hermes tokenscope route recommend --quality-target P` | Search for a routing policy (pre-call rules, greedy) that lowers simulated cost while each target model's recorded quality clears P; labelled in-sample unless `--holdout-days`; `--write FILE` saves a policy `route simulate` accepts; never routes anything ([docs/routing.md](routing.md#route-recommend)) |
| `hermes tokenscope cache-sim [--thresholds LIST] [--ttl-hours H] [--json]` | Measure how much recorded traffic is redundant and what a semantic cache would have saved net of estimated wrong hits; follow-ups, tool-dependent and mutable turns excluded by default and counted; text never printed; builds no cache ([docs/cache-sim.md](cache-sim.md)) |
| `hermes tokenscope status` / `doctor` | Is the ledger healthy? Any rows dropped? |
| `hermes tokenscope help` | Everything else (experiments, what-if simulation, pilot check) |
