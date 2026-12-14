# Plugin catalog submission

Draft for the Hermes plugin catalog (`plugin-catalog/tokenscope.yaml` in `NousResearch/hermes-agent`). Rules: https://hermesagent.com/docs/developer-guide/plugins/catalog-submission. Opening the PR is a publishing step and needs the owner's go-ahead.

## Pre-flight (run against a clean clone at the commit to pin)

```bash
git clone https://github.com/bdaly3412/tokenscope && cd tokenscope && git checkout <sha>
hermes plugins validate . --install-deps
```

Expected: `Validation passed.` with one warning, explained in the PR description below:

- `provides_hooks declares pre_api_request but register() did not register them`: the hook is registered only after the user opts in with `hermes tokenscope cachebust on`, because registering it makes Hermes copy every request. The validator's isolated probe runs with cache-bust off.

## Entry (`plugin-catalog/tokenscope.yaml`)

```yaml
name: tokenscope
title: TokenScope
repo: https://github.com/bdaly3412/tokenscope
sha: <40-hex commit of the v0.8.0 tag>
version: "0.8.0"
description: "See where your tokens go: a local, read-only usage ledger recorded from Hermes hooks, with a CLI (`hermes tokenscope`), a dashboard tab, a desktop tab and an optional context-size alert. Disclosure — no outbound network calls and no telemetry; reads Hermes state.db read-only and, only on request, Claude Code transcripts; the opt-in OTLP receiver binds loopback only; `outcome run`, `eval run` and `compress-experiment run` execute commands the user supplies and can spend model quota."
maintainer: bdaly3412
tier: community
category: tools
docs_url: https://github.com/bdaly3412/tokenscope#readme
requires_hermes: ">=1.0.0"
readme: true
platforms: []
capabilities:
  provides_tools: []
  provides_hooks: [post_api_request, api_request_error, post_auxiliary_call, pre_llm_call, pre_api_request]
  provides_middleware: []
  requires_env: []
```

## PR description

**What it does.** Records token usage metadata (model, token counts, timings, session ids; never prompt or response text) from Hermes hooks into a local SQLite ledger, and reports it through `hermes tokenscope`, a dashboard tab and a desktop tab. Optional alert adds one short note to the next message when a chat's context gets large.

**Hermes surfaces.** `ctx.register_hook` (`post_api_request`, `api_request_error`, `post_auxiliary_call`, `pre_llm_call`; `pre_api_request` only after `cachebust on`), `ctx.register_cli_command`, `ctx.on_unload`, `dashboard/manifest.json`, and a Desktop plugin (`desktop/plugin.js`) that uses only the plugin SDK. No core overrides, no Python dependencies, no binaries, no self-updater.

**Rule 13 disclosures.**
- Network: no outbound calls, no telemetry. `tokenscope otlp-receiver` is an opt-in foreground listener that refuses non-loopback addresses.
- Reads outside its own data (read-only): Hermes `state.db` and session files; Claude Code transcripts under `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`) only with `ingest claude-code` / `--source claude-code`. Never reads `.env`, `auth.json` or other credential stores.
- Shell commands: none on its own. `outcome run`, `eval run` and `compress-experiment run` execute commands the user passes, with the user's environment minus `HERMES_YOLO_MODE` (a suite cannot set it), so a Hermes they start still asks for approval; `compress-experiment run` refuses without `--confirm-spend` when a task calls a model.
- Background work: an in-process writer thread, stopped on unload. No process outlives Hermes.
- Stored data: ledgers and settings under `<hermes home>/tokenscope/` and `<profile>/tokenscope/`; handoff files in the chat's `.hermes-handoff/` folder when the alert fires, plus one line adding that folder to the clone's local `.git/info/exclude`. Opt-in `cachebust on` stores an HMAC key and keyed digests of the system prompt, tool schemas and message history (`cachebust off` deletes both). Optional `experiment` reports go to `~/Documents/TokenScope-Reports/`. No credentials stored.
- `pre_api_request` is declared but registered only after `hermes tokenscope cachebust on`, so the validator's probe warns that it was not registered.

**Screenshots.** Dashboard tab and desktop tab (attach at submission).
