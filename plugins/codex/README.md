# TokenScope for Codex

TokenScope is a local-first profiler for AI-agent token usage. This plugin keeps your TokenScope ledger fresh while you work in Codex and adds skills that read it: `usage`, `context-waste`, `optimise` and `dashboard`. Nothing leaves your machine.

## Requirements

The plugin does not bundle the profiler. Install the `tokenscope` CLI from PyPI (the distribution is `tokenscope-ai`) with `uv tool install tokenscope-ai` or `pipx install tokenscope-ai`. You need a release that ships `tokenscope hook` (the one after 0.9.0). Without the CLI the hooks do nothing and never fail.

## Install

```
codex plugin marketplace add bdaly3412/tokenscope
codex plugin add tokenscope@tokenscope
```

Codex does not run plugin hooks until you trust them: open `/hooks` in the Codex CLI, review the three TokenScope hooks and trust them. After an update that changes a hook, Codex asks again.

## Update

```
codex plugin marketplace upgrade tokenscope
```

## Uninstall

```
codex plugin remove tokenscope@tokenscope
codex plugin marketplace remove tokenscope
```

## What the hooks do

On session start, after each turn and at session end the plugin runs `tokenscope hook`. It starts at most one background `tokenscope ingest` (at most once a minute, never two at once), prints nothing the agent can act on, and always exits 0 so it can never block or fail your session. The ingest only reads your local session files and writes token counts to your TokenScope ledger.

## Privacy

Only counts, model names, timestamps and session ids are stored. Prompts, replies, tool output, file paths and commands are never written. No network access, no model calls, no telemetry. Details: https://github.com/bdaly3412/tokenscope/blob/main/docs/plugins.md

Token counts are a proxy for use, not billing, and your plan limits are not visible to TokenScope. Do not also send the same agent through OTLP: that would count its usage twice.

Licence: Apache-2.0. Source: https://github.com/bdaly3412/tokenscope
