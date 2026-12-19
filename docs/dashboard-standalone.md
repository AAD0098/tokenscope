# Standalone dashboard (`tokenscope dashboard`)

A local web page over every ledger TokenScope can read: Hermes profiles and `agent:<name>` ledgers (Claude Code, Codex, any SDK/OTLP agent). It does not need Hermes. The Hermes dashboard tab is unchanged; both use the same builders (`tokenscope/dashboard_data.py`) and the same payload shapes ([dashboard-v2-api.md](dashboard-v2-api.md)).

```
tokenscope dashboard [--home HOME] [--port N] [--no-open] [--days N]
```

It prints a URL such as `http://127.0.0.1:53124/?token=...` and opens it in your browser (`--no-open` to only print). `--port 0` (default) picks a free port. `--days` is the range the page opens with (1-90, anything else is rejected; the page also clamps `?days=` to 1-90). Ctrl-C stops it. Import data first if the page is empty: `tokenscope ingest claude-code`, `tokenscope ingest codex`.

## Security model

The server is read-only and meant for one person on one machine.

| Control | What it does |
|---|---|
| Loopback only | Binds `127.0.0.1`; there is no option to bind anything else. |
| Per-run token | `secrets.token_urlsafe(32)`, new on every start. The page needs `?token=` in its URL; every `/api/*` request needs it as the `X-TokenScope-Token` header (the page's script reads it from its own URL). Wrong or missing: HTTP 403. Compared in constant time. Static `app.js` and `app.css` hold no data and need no token. |
| Host check | `Host` must be `127.0.0.1:<port>` or `localhost:<port>`, so a DNS-rebinding page cannot read it. A present `Origin` must be the same origin. |
| Methods | GET and HEAD only; everything else is 405. No CORS headers are ever sent, so other sites cannot read responses. |
| Browser policy | `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; ...; frame-ancestors 'none'` (no inline script or style, no external fonts, CDNs or requests), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on the API. |
| Nothing from a request becomes a path | Static files are looked up by name in a table of the three shipped files (`/static/../x` is 404). `source=` is compared with the list of known ledgers and never used as a path; an unknown value is `400 {"status":"error","issues":["unknown source"]}`. |
| Logging | The request line is never logged (the page URL carries the token). Only the start-up banner is printed. |
| Errors | Always a JSON body with `status` and the exception class name only (`"models raised RuntimeError"`), never a traceback or HTTP 500 from a builder. |

The browser is opened on a private redirect file (a `0600` file in a `0700` temp directory, deleted when the server stops), so the token is never on a browser's command line (visible to other local users in `ps`/`/proc`). The page reads the token from its URL once, keeps it in the tab's `sessionStorage` (a reload in the same tab still works) and removes it from the address bar with `history.replaceState`, so it is not written to browser history by the page itself. The full URL is still printed to your terminal, and the first navigation (the redirect) may be recorded by the browser; the token is worthless after the server stops. Snap and Flatpak browsers (for example Ubuntu's default Firefox) cannot read files in `/tmp` and show "file not found": open the printed URL instead, or start with `--no-open`. A request line must be read within 5 s of connecting or the connection is closed (slow-client protection). Anyone who can run code as you on this machine can read your ledgers directly anyway; the token and Host check exist to stop *web pages* and other local *users* from reading the API, not to defend against your own account.

## Scope

Standalone mode defaults to **all sources** (the same as the CLI with no `--profile`): the local user owns all local data. The **Agents** picker in the header (one choice; the API takes one `source`) lists only ledgers that exist: `All agents` first, then agents with a call inside the selected date range, most recent first. Agents with no call in the range sit behind **Show all**; typing in the search box searches every ledger. Escape closes the picker; Down moves from the search box to the list. The active scope is repeated under the header ("Showing all agents · last 7 days"). `?source=` on any API route narrows to one id from `/api/sources` (`default`, a Hermes profile name, or `agent:<name>`).

## Layout

The page reads top to bottom, most urgent first:

1. **Attention**: *context status* (a hand-off warning only for a live chat at or past a threshold, always with when it was measured; idle chats are shown as old readings, never as warnings; per-agent meters and thresholds behind a disclosure) and the *top three findings*. Each finding is a plain-English headline, one observation sentence with the engine's own number and qualifier ("up to", "about"), its evidence level ("Observed in your data", "Inferred: the cause is not verified") and a suggestion. The rule, evidence, possible cause, other explanations, trade-offs, how to check it worked and its limits are behind **Why am I seeing this?**. Cards follow the engine's order (evidence, then actionability, then breadth); sizes are not compared between cards.
2. **Overview**: calls, input / output tokens, cache-read share and **relative usage** (weighted units), with the weighting formula behind **How is this calculated?**, and one line naming the leading agent and model.
3. **Usage and where it comes from**: the daily trend (exact values behind **Show exact values**), the top agents and models (every model column behind **View all models**) and the three heaviest sessions (every column, including peak prompt, rebuilds and last call, behind **View session details**).
4. **Advanced details**: unusual activity (the primary line says "Not enough history yet to assess unusual activity" until something could be scored, so a zero is only shown when an assessment happened; baseline and coverage behind a disclosure) and the cache-read share per day.

Every disclosure is a native `<details>` element, so it opens with Enter or Space and is announced as expanded or collapsed.

## API

All routes are `GET /api/<route>?days=&source=` with the token header. Payloads are the ones in [dashboard-v2-api.md](dashboard-v2-api.md) (`overview models sessions trend anomalies tools waste optimise recommendations context windows`), plus `status` and `scope: {source, label}`. `models` additionally carries `totals` (the headline sums) and `weights` (the default weighting, for the formula). Additive fields for the page: `anomalies.assessment` (`days` and `sessions`: `assessed`, `insufficient_history` or `nothing_to_assess`), `context.attention` (the chat a hand-off warning is about, or null) and `context.chats[].measured_at` (UTC), and per finding in `optimise` a `plain` card (`headline`, `observation`, `evidence`, `measured`) plus `reason`, `tradeoffs`, `cause` and `alternatives`; `optimise.order` says how cards are ordered. `refresh=1` bypasses the cache.

`/api/sources` returns `{status, sources: [{id, kind: "hermes-profile"|"agent", label, calls, first_call, last_call}]}`: counts and UTC times only.

`status`: `ok`; `missing` (no ledger for the scope: shown as how-to-get-data, never as zeros); `error` (+ `issues`). `unavailable`, `partial` and `empty` from the Hermes tab are not used here: the builders run in-process, and a window with no calls is an `ok` payload with `calls: 0` that the page words as "no calls in this window".

Payloads are cached 30 s per route, source and range (bounded, single-flight, `tokenscope/ttlcache.py`); an older payload is served for up to 5 more minutes while one background refresh recomputes it, and the page then shows "cached Ns ago". The page's Refresh button asks for fresh data. Ledger scans are shared by the routes of one page load and dropped 5 s after the last one.

## What is measured and what is estimated

- **Measured**: calls, input / output / cache-read / cache-write tokens, cache rebuilds (calls that wrote >= 30K cache tokens), context size: counts as the provider reported them to the ledger. A call that did not report a field is *unknown* and shown as `-` with "n calls did not report this", never as 0. Days before the ledger started are drawn as gaps in the trend, not as empty days.
- **Estimate**: weighted units (a proxy that weights token classes; **not billing**), tool-result tokens (characters / 4), re-read exposure (an upper bound when no compression boundary is detected), and any finding whose evidence level is not `observed`/`measured`.
- No dollar amounts and no savings claims anywhere. No prompts, replies, tool arguments, file paths or raw session ids: sessions are 8-character hashes.

## Limits

The context meter reads Hermes chats only (Claude Code and Codex ledgers carry no live context size). A ledger keeps 7 days by default (`TOKENSCOPE_RETENTION_SECONDS`), so ranges beyond that show only what is retained. The page needs a current evergreen browser (ES modules, `fetch`, CSS grid).
