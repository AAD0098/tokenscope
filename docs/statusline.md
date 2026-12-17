# Status line (`tokenscope statusline`)

Status: **unreleased**. One short line for Claude Code's status bar:

```
ctx 8% · cache 91% · Opus · 24h 7.2M tok
```

- `ctx` is `context_window.used_percentage`, `cache` is `prompt_cache.hit_ratio`, then the model name. Each part is left out when Claude Code does not send it.
- `24h ... tok` is input plus output tokens recorded in the last 24 hours across every TokenScope ledger (Hermes, Claude Code, Codex, SDK agents), summed in SQL. The agents count tokens differently (Codex input includes cached tokens), so a Codex-heavy day dominates the total: read it as a rough activity signal, not a comparable cost. A trailing `+?` means some calls had unknown usage, which is not counted as zero. The number is cached in `<home>/tokenscope/statusline-cache.json` for 60 seconds and only refreshed when that file is older, so each call stays quick. If a refresh fails or takes over a second, the last value (up to 24 hours old) is shown with a trailing `~`. Without a ledger, or with no rows in the window, the part is omitted.
- No money is shown, even though Claude Code supplies `cost.total_cost_usd`; that field is ignored.
- Stdin is read up to 256 KiB and any missing or malformed field is tolerated. On any error, including an unknown flag, it prints a minimal line (`tokenscope`) and exits 0.
- `--ascii` replaces the `·` separator and any non-ASCII character. `--home` selects the ledger home.

## Set up

A plugin cannot declare `statusLine`; it is a key in your `settings.json`. TokenScope never edits that file. Print the snippet and paste it yourself:

```bash
tokenscope statusline --print-config
```

```json
{
  "statusLine": { "type": "command", "command": "tokenscope statusline", "padding": 0 }
}
```

Speed: the command skips the full CLI parser. On a Windows dev machine a warm call measured about 160 ms against about 105 ms for an empty Python start; the rest is TokenScope.
