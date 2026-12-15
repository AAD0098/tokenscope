# TokenScope dashboard tab (v2)

A tab in the Hermes web dashboard (`hermes dashboard`, verified against v0.23.3 and v1.0) that answers two questions in a
10-second read: **where is my Hermes usage going** (a proxy, not quota or billing), and **what should I change**. Plain JS against the host's
`window.__HERMES_PLUGIN_SDK__` (no build step, no bundled React), inheriting the host theme. Data comes from the JSON
routes in [`dashboard-v2-api.md`](dashboard-v2-api.md); all numbers are weighted units (`proxy, not billing`) or
estimates. No dollar amounts, no savings claims.

```
dashboard/
  manifest.json      tab /tokenscope, after Kanban; entry dist/index.js, css dist/style.css, api plugin_api.py
  plugin_api.py      /overview /tools /waste /context /windows /recommendations (+ legacy /summary, no UI)
  dist/index.js      page (SDK.React, SDK.components.Button, SDK.fetchJSON)
  dist/style.css     layout; reads the host's --midground / --background / --color-* / --radius tokens
```

## Page, top to bottom

| Section | Route | Notes |
|---|---|---|
| **Context left in your chats**: the `default` profile's main chat ("your main chat") large, then up to two other profiles' latest chats; % of the cap, OK / Hand off soon / Hand off now, age of the last call. When the main chat is at hand-off it leads the page (above What to do first) with a bold "Do this:" and its duplicate recommendation is dropped | `context` | cap, ticks and the 75% / 94% text come from the payload (`cap`, `handoff_soon`, `handoff_now`); unknown shows `—`, never 0% |
| **What to do first**: ranked by a fixed priority; #1 large, others compact; each has a bold one-line **Do this:** and secondary numbers | `recommendations?days=7` | **✓ Measured** (filled) vs **≈ Estimate** (dashed, italic); an upper bound reads **up to N** with a one-line note that it can exceed total usage |
| **Usage**, Last 24 hours / Last 7 days toggle (default 7 days, to match the sections around it): calls, weighted units, change with both numbers (neutral colour: no threshold is defined); by model, profile, project (all percent) | `overview?days=7` | home-folder sessions read "no project (home folder)"; no earlier period reads "no earlier data to compare" |
| **Tools that get re-read**: top tools and terminal command families by re-read estimate; **CCE (code search) calls: N** | `tools?days=7` | re-read = result size × later turns, *up to* when no compression boundary capped it; "How these are estimated" holds the API's own notes |
| **Other waste found** (kinds already in What to do first are not repeated): what, tokens (≈), count, worst, fix; `heuristic` tag where the API says so | `waste?days=7` | |
| **Subscription windows** per route (5h, week) | `windows` | used and highest seen; one "Limit unknown for N windows" line with the `tokenscope/limits.json` hint instead of one per window; with a limit: used of limit, %, meter, and the reserve (a dash-style "not reported" when the payload has none) |

The v1 token-summary UI (composition bar, per-task table) was folded away: it listed everything and answered neither
question. `GET /summary` and its backend tests remain, unused by the page.

## States

Each section loads, fails and empties independently. Loading: "Loading …". HTTP/network failure: "Could not reach the
dashboard". Payload `status: unavailable` (tokenscope not importable): "could not be loaded where the dashboard runs (<exception class>)" (plus one
page-level notice when recommendations and usage both say so). `status: error`: "could not be computed". Empty: a plain sentence
per section. Refresh re-requests everything; the backend answers repeats within 30 s from a bounded cache, and identical requests in flight are computed once.

The page sends no profile and no `all=1`: the server answers for the host's active profile, including model and project metadata from that profile's `state.db`, and
returns the scope it used (`scope`); the header shows that ("Profile X only"). A **This profile / Combined** toggle appears only when the server reports
`combined_available` (the host set `TOKENSCOPE_COMBINED_PROFILES`, see [dashboard-v2-api.md](dashboard-v2-api.md)); choosing Combined sends `scope=combined`
and drops the previous report. Switching profiles never shows the previous profile's report: cached reports are keyed by profile set.

## Desktop app (the Electron sidebar)

The Hermes **desktop** app does not read `dashboard/manifest.json`; it has its own plugin runtime. The repo's `desktop/plugin.js` is the
desktop half of the same package: plain ESM, no build step, one default-exported `HermesPlugin` (`id: 'tokenscope'`) that registers

- a page at `/tokenscope` with the same v2 content as the web tab (same logic as `dashboard/dist/index.js`; data through
  `ctx.rest`, which the app scopes to `/api/plugins/tokenscope/*`, so the six routes above are the only backend it touches);
- a sidebar row **TokenScope** (codicon `graph`) with `order: 51`. The app sorts contributions ascending and Kanban's row is `50`, so it lands directly under Kanban.

Styling is injected as one `<style>` (removed on disable) and reads the desktop's `--ui-*` tokens (an opaque `--ui-bg-editor` for text on filled labels, because `--ui-bg-card` is a translucent tint).

**Install.** `<root>/plugins/tokenscope/desktop/plugin.js` must be a *regular file* in a *real* `desktop/` folder. Do not junction or symlink `desktop/`:
Electron (and `hermes_cli/desktop_plugin_halves.py`) refuse a desktop half that contains a link ("links are not installed"). On this machine
`plugin.js` is a hard link to the repo file (`os.link`); a plain copy works too. After editing, re-sync the copy (hard links survive an in-place
edit but not a `git checkout` that replaces the file) and use **Rescan**.

**Enable.** A unified package's desktop half ships **off**: Electron copies it into `<root>/desktop-plugins/tokenscope/` on launch or Rescan and it shows in
Capabilities -> Plugins (Hermes Market -> Plugins in the redesign) as *TokenScope*, disabled until toggled. The agent half must also be in `plugins.enabled`
(it already is). Toggling is live; no restart after that.

**Tests.** `tests/test_desktop_plugin.py` (static: default export, both contributions, order 51, import allow-list, the host's
`plugin_validate_desktop` lint, no dollar figures, token-only colours, manifest position). `tests/desktop/runtime-registration.test.tsx` runs the file through the
desktop's real runtime loader under vitest (copy it into `apps/desktop/src/contrib/`, see its header): both contributions register, the page renders from the fixture
payloads, no request carries `all=`, `profile=` or `scope=`, the error state shows, and disabling removes row and styles.

## Install (user plugin)

`hermes plugins install bdaly3412/tokenscope --enable` puts `dashboard/` and `desktop/` in place as real folders, and
`plugin_api.py` loads the sibling `tokenscope/` package by file path, so nothing is installed into the host's Python.
Restart the dashboard (`hermes dashboard`). Open it as any profile: the API walks `<root>/profiles/*`.

## Tests

```
python -m pytest tests/test_dashboard_backend.py tests/test_dashboard_integration.py tests/test_dashboard_v2.py tests/test_dashboard_render.py
TOKENSCOPE_EVIDENCE=1 python -m pytest tests/test_dashboard_render.py   # keep element screenshots (git-ignored)
```

- `render` (Playwright, real isolated host, `hermes_cli.web_server.app`): v2 routes are intercepted with invented
  payloads in the API-doc shape; asserts content per section, the Today/This week toggle and keyboard reach, ok / empty /
  unavailable / error / unreachable states, limit known vs unknown, context statuses, three host themes, no console errors,
  no sideways scroll at 1440/1024/768/390, and WCAG contrast >= 4.5 on text elements (it caught raw red at 4.26 on the card). One test uses the real, unmocked routes.
- `backend` / `integration` / `v2`: unchanged contracts: `/summary` taxonomy, host auth, no creation on GET, and the six v2 routes.
- Element screenshots of the tab are cut at the viewport by the host's inner scroll container; use a tall viewport for full-page shots.

## Known limits

- Context % reflects the newest main call of the active profile (of every authorized profile in the combined view), which may be the session you are in right now.
- Recommendations, tools and waste are fixed at 7 days; only the usage block follows the toggle.
- Evidence labels for unknown keys are humanised from the key name; a new rule in the API shows up as raw numbers until a label is added to `EVID` in `index.js`.
- Not tested: `plugins.isolation: host` mode, a screen reader, axe, and the host's real multi-profile switcher beyond ignoring it.
- Reads leave SQLite `-shm` sidecars next to each ledger (WAL, `mode=ro`); a GET is not strictly side-effect-free on disk.
