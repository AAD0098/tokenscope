# Plugin catalog submission

The entry submitted to the Hermes plugin catalog as `plugin-catalog/tokenscope.yaml` in `NousResearch/hermes-agent`. Upstream rules: [catalog-submission.md](https://github.com/NousResearch/hermes-agent/blob/main/apps/docs/content/en/developer-guide/plugins/catalog-submission.md) and [plugin-catalog/README.md](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/README.md). The entry pins the full commit SHA of the release tag; bump it only to a newer tested release.

## Pre-flight (a clean clone at the commit to pin)

```bash
git clone https://github.com/bdaly3412/tokenscope && cd tokenscope && git checkout <full sha of the tag>
hermes plugins validate . --install-deps
```

Expected: `Validation passed.` with one warning:

- `provides_hooks declares pre_api_request but register() did not register them`. The hook is registered only after the user opts in with `hermes tokenscope cachebust on`, because registering it makes Hermes copy every request. The validator's isolated probe runs with cache-bust off. The upstream CI treats this as a warning, not a failure.

## Entry

`<sha>` is the full commit of the `v0.10.0` tag (`git rev-parse v0.10.0^{commit}`); the screenshot URLs use the same SHA, so they show the pinned release.

```yaml
name: tokenscope
repo: https://github.com/bdaly3412/tokenscope
sha: <sha>
title: TokenScope
description: >-
  Local-first profiler for AI agent token usage, context waste and cache behaviour. After each model
  call it records the metadata Hermes reports (model, provider, token and cache counts, timings,
  session and profile ids) to a per-profile SQLite ledger, then shows which tools flood the context
  with output re-read on every later turn, which files are read again and again, which idle sessions
  rebuild their prompt cache, and how full the current chat is. Adds `hermes tokenscope …` reports,
  a read-only dashboard tab and a Desktop tab (plugin SDK only). Observe-only: it never changes a
  request, a response, a route or a setting and makes no model calls. Figures are token counts and
  weighted units, a proxy, never a bill. The same CLI runs standalone (PyPI distribution
  `tokenscope-ai`) on Claude Code transcripts and OTLP files.
  Disclosure — no Python dependencies, no network calls, no telemetry, no credentials read or
  stored, no self-update, no Hermes core patching. Stores usage metadata and its settings, never
  prompt or response text, under `<profile home>/tokenscope/` (seven days by default, 64 MiB cap;
  kept when the plugin is disabled or removed). A writer thread runs from load to unload. Reads
  Hermes `state.db` and session files read-only; Claude Code transcripts only with `ingest
  claude-code`. Context alert (pre_llm_call, on for the default profile's top-level chats, `alert
  off` stops it): at 120K/150K prompt tokens, or 60K after an idle hour, adds one note to the user
  message asking the agent to tell you and write a handoff in the working folder with its own
  tools; with `--auto-file on` (off by default) a short-lived daemon thread writes
  `.hermes-handoff/auto-*.md` there (date, branch, recent file names; reads `.git` files, never
  runs git) and adds the folder to `.git/info/exclude`. pre_api_request is registered only after
  `cachebust on` (off by default); it then stores an HMAC key and keyed digests of request
  prefixes, which `cachebust off` deletes. CLI-only, never from a hook: `otlp-receiver` listens on
  loopback only, in the foreground; `experiment` writes `~/Documents/TokenScope-Reports/`;
  `outcome run`, `eval run` and `compress-experiment run` run commands you supply (and `taskkill`
  on Windows to stop a timed-out one) and can spend model quota; compress-experiment needs
  `--confirm-spend` for that, and none can set HERMES_YOLO_MODE.
maintainer: bdaly3412
tier: community
category: tools
requires_hermes: ">=1.0.0"
version: "0.10.0"
docs_url: https://github.com/bdaly3412/tokenscope#readme
readme: true
image: https://raw.githubusercontent.com/bdaly3412/tokenscope/<sha>/docs/img/banner.png
screenshots:
  - https://raw.githubusercontent.com/bdaly3412/tokenscope/<sha>/docs/img/dashboard-overview.png
  - https://raw.githubusercontent.com/bdaly3412/tokenscope/<sha>/docs/img/dashboard-finding.png
  - https://raw.githubusercontent.com/bdaly3412/tokenscope/<sha>/docs/img/dashboard-usage.png
  - https://raw.githubusercontent.com/bdaly3412/tokenscope/<sha>/docs/img/catalog/synthetic-cli-profile.png
platforms: []
known_issues:
  - "Restart the gateway (or reopen Hermes) after installing so the hooks load."
  - "pre_api_request is declared but registered only after `hermes tokenscope cachebust on`, so the validator warns it was not registered."
capabilities:
  provides_tools: []
  provides_hooks:
    - post_api_request
    - api_request_error
    - post_auxiliary_call
    - pre_llm_call
    - pre_api_request
  provides_middleware: []
  requires_env: []
```

## Images

The catalog's `image:` is the card banner (2:1, 1200x600), and `screenshots:` fills the Marketplace gallery (up to six). The README at the pinned commit also renders on the Marketplace page: raw HTML is dropped, so it uses Markdown images with repo-relative paths, which resolve against the pinned commit. Mermaid and `<details>` do not render there either, so the README uses an SVG diagram and no fold-outs. All images show **synthetic** data from `tokenscope demo`, not anyone's real usage:

- `docs/img/banner.png`: the card image.
- `docs/img/dashboard-overview.png`, `dashboard-finding.png`, `dashboard-usage.png`: the standalone dashboard (`tokenscope dashboard --home demo --days 14`), captured at 1280 px wide.
- `docs/img/catalog/synthetic-cli-profile.png`: `tokenscope profile --home demo`, recorded with `scripts/render_terminal_svg.py`.

The Desktop tab shares its data and components with the dashboard tab; it is not shown separately. When you bump `sha`, re-pin every `image` and `screenshots` URL to the new commit.

## Notes for the PR description

- Integration: `ctx.register_hook` (four hooks always, `pre_api_request` only after `cachebust on`), `ctx.register_cli_command`, `ctx.on_unload`, `dashboard/manifest.json`, and `desktop/plugin.js` (plugin SDK only).
- Evidence: the [pilot report](pilot-report.md) covers 2,214 reconciled successful main calls in eligible closed Hermes sessions on one owner's machine. It checks the ledger against Hermes' own accounting, not against provider bills.
- Limitations: token figures are what Hermes reports; providers that omit cache counts show them as unknown, not zero. Live use has been on Windows. Linux and macOS are covered by the CI matrix only.
