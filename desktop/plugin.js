// TokenScope desktop half: a /tokenscope page + a sidebar row right under Kanban (order 51).
// Plain ESM, no build step (hermes_cli/plugin_validate_desktop.py applies). Same v2 content and rules as
// dashboard/dist/index.js (web dashboard); data comes from the plugin's own /api/plugins/tokenscope routes
// via ctx.rest (contract: docs/dashboard-v2-api.md). Every figure is a proxy or an estimate, never a bill.
import { Button } from '@hermes/plugin-sdk'
import { createElement, Fragment, useCallback, useEffect, useState } from 'react'

const h = createElement
let rest = () => Promise.reject(new Error('TokenScope is not registered'))  // set by register(ctx)
const STYLE_ID = 'tokenscope-desktop-style'
const DASH = '—'
const CSS = `
/* TokenScope v2 (desktop): inherits the desktop theme through its --ui-* tokens. The host's themes are tints of
   one colour, so rank/emphasis comes from size, weight, fill vs outline and position; colour only adds to status text. */
.ts-root { height: 100%; overflow-y: auto; }
.ts-page {
  --ts-fg: var(--ui-text-primary);
  --ts-bg: var(--ui-bg-editor);  /* opaque: --ui-bg-card is a translucent tint, unusable as text on a filled label */
  --ts-muted: var(--ui-text-secondary);
  --ts-hair: color-mix(in srgb, var(--ui-text-primary) 14%, transparent);
  --ts-raise: var(--ui-bg-card);
  --ts-fill: color-mix(in srgb, var(--ui-text-primary) 62%, transparent);
  --ts-track: color-mix(in srgb, var(--ui-text-primary) 14%, transparent);
  --ts-warn: var(--ui-status-warning);
  --ts-bad: var(--ui-red);
  --ts-warn-text: color-mix(in srgb, var(--ts-warn) 72%, var(--ts-fg));  /* text-grade amber: the raw warning token is ~4.3:1 on the tinted card */
  --ts-r: var(--radius, 0.5rem);
  --ts-r-s: calc(var(--ts-r) * 0.5);
  margin-inline: auto;
  display: grid; grid-template-columns: minmax(0, 1fr); gap: 2rem; max-width: 76rem; padding: 0.5rem clamp(0.75rem, 2vw, 1.5rem) 3rem; /* inline padding: nothing sits flush against the host's edge */
  font-variant-numeric: tabular-nums;
}
.ts-page * { box-sizing: border-box; }
:where(.ts-page) :is(h1, h2, h3, p, ul, ol, dl, dd, dt) { margin: 0; padding: 0; }  /* :where keeps the reset at zero specificity so .ts-note / .ts-do spacing below still applies */
.ts-page :is(ul, ol) { list-style: none; }
/* header */
.ts-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 1rem; }
.ts-h1 { font-size: 1.625rem; line-height: 1.2; font-weight: 650; text-wrap: balance; }
.ts-sub, .ts-fine, .ts-loading { color: var(--ts-muted); font-size: 0.9375rem; line-height: 1.45; max-width: 62ch; }
.ts-sub { margin-top: 0.35rem; }
.ts-loading { padding-block: 0.5rem; }
/* sections: hairline-separated, not boxed; only the two answers up top get a surface */
.ts-sec { display: grid; gap: 1rem; align-content: start; min-width: 0; }
.ts-sec:not(.ts-first-sec):not(.ts-ctx-sec) { border-top: 1px solid var(--ts-hair); padding-top: 1.25rem; }
.ts-sec-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.5rem 1rem; }
.ts-h2 { font-size: 1rem; font-weight: 650; }
.ts-aside { color: var(--ts-muted); font-size: 0.875rem; }
.ts-aside-group { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem 1rem; }
.ts-aside-note { color: var(--ts-muted); font-size: 0.875rem; max-width: 34ch; line-height: 1.35; }
.ts-oneline { font-size: 0.9375rem; color: var(--ts-muted); border-top: 1px solid var(--ts-hair); padding-top: 1rem; }
.ts-oneline strong { color: var(--ts-fg); }
.ts-bottom-one { border-top: 0; padding-top: 0; grid-template-columns: minmax(0, 1fr) !important; }
.ts-bottom-one .ts-routes { grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr)); gap: 1.25rem 2.5rem; }
.ts-page pre.ts-code { margin: 0.25rem 0 0; padding: 0.6rem 0.8rem; background: var(--ts-track); border-radius: var(--ts-r-s); overflow-x: auto; font-size: 0.8125rem; line-height: 1.5; color: var(--ts-fg); }
.ts-page pre.ts-code code { background: none; padding: 0; font-size: inherit; overflow-wrap: normal; white-space: pre; }
.ts-h3 { font-size: 0.875rem; font-weight: 600; color: var(--ts-muted); margin-bottom: 0.5rem; }
.ts-tag { display: inline-block; font-size: 0.75rem; font-weight: 500; border: 1px solid var(--ts-hair); border-radius: 999px; padding: 0 0.45rem; color: var(--ts-muted); margin-left: 0.5rem; line-height: 1.5; white-space: nowrap; }
.ts-top { display: grid; gap: 1.25rem; grid-template-columns: minmax(0, 1fr); }
.ts-first-sec, .ts-ctx-sec { background: var(--ts-raise); border: 1px solid var(--ts-hair); border-radius: calc(var(--ts-r) * 1.5); padding: 1.5rem; }
@media (min-width: 1000px) { .ts-top { grid-template-columns: minmax(0, 1.75fr) minmax(16rem, 1fr); } .ts-top-hot { grid-template-columns: minmax(0, 1fr); } }
.ts-ctx-hot { border-color: var(--ts-warn); border-width: 2px; }
.ts-ctx-hot:has([data-status="handoff-now"]) { border-color: var(--ts-bad); }
/* what to do first: one dominant item, a quiet ranked list beneath */
.ts-first-top, .ts-rest-top { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; }
.ts-rank { display: inline-grid; place-items: center; flex: none; width: 2.25rem; height: 2.25rem; border-radius: 50%; border: 2px solid var(--ts-fg); font-size: 1.125rem; line-height: 1; font-weight: 700; color: var(--ts-fg); }  /* one badge shape for every rank */
.ts-first-top .ts-rank { width: 3rem; height: 3rem; font-size: 1.5rem; background: var(--ts-fg); color: var(--ts-bg); }  /* rank 1 is the same badge, larger and filled */
.ts-rank-s { margin-top: 0.1rem; }
.ts-first-title { font-size: 1.625rem; line-height: 1.2; font-weight: 650; text-wrap: balance; margin-top: 0.25rem; max-width: 30ch; }
.ts-do { margin-top: 0.6rem; font-size: 0.9375rem; line-height: 1.4; font-weight: 650; max-width: 62ch; }
.ts-first .ts-do { font-size: 1.25rem; margin-top: 0.75rem; }
.ts-do-s { font-size: 0.9375rem; }
.ts-first .ts-ev { margin-top: 1rem; }
.ts-first .ts-ev dd { font-size: 1.125rem; font-weight: 600; line-height: 1.2; }
.ts-upto { font-size: 0.75rem; font-weight: 700; letter-spacing: 0.02em; border: 1px solid var(--ts-fg); border-radius: var(--ts-r-s); padding: 0 0.3rem; margin-right: 0.15rem; vertical-align: 0.1em; }
.ts-ev { display: flex; flex-wrap: wrap; gap: 0.5rem 1.5rem; margin-top: 0.6rem; }
.ts-ev div { display: flex; flex-direction: column; gap: 0.1rem; min-width: 0; }
.ts-ev dd { font-weight: 600; overflow-wrap: anywhere; }
.ts-ev dt { color: var(--ts-muted); font-size: 0.875rem; }
.ts-rest { display: grid; margin-top: 1.5rem; border-top: 1px solid var(--ts-hair); }
.ts-rest li { display: flex; gap: 0.75rem; padding-block: 0.9rem; border-bottom: 1px solid var(--ts-hair); }
.ts-rest li > div { flex: 1; min-width: 0; }
.ts-rest-title { font-size: 0.9375rem; font-weight: 600; line-height: 1.3; }
.ts-sec > .ts-fine, .ts-first-sec > .ts-fine { margin-top: 0.25rem; }
/* measured = filled, estimate = dashed outline: differ by shape and word, not colour */
.ts-conf { flex: none; font-size: 0.8125rem; font-weight: 600; padding: 0.15rem 0.65rem; white-space: nowrap; }
.ts-conf[data-kind="measured"] { background: var(--ts-fg); color: var(--ts-bg); border: 1px solid var(--ts-fg); border-radius: 999px; }
.ts-conf[data-kind="estimate"] { border: 1px dashed var(--ts-fg); color: var(--ts-fg); border-radius: var(--ts-r-s); font-style: italic; }
/* context meter */
.ts-ctx { display: grid; gap: 1.5rem 3rem; align-items: start; }
.ts-ctx-main { display: grid; gap: 0.5rem; min-width: 0; }
.ts-ctx-who { font-size: 0.9375rem; color: var(--ts-muted); }
.ts-ctx-who strong { color: var(--ts-fg); }
@media (min-width: 1000px) { .ts-ctx-hot .ts-ctx { grid-template-columns: minmax(0, 1.6fr) minmax(15rem, 1fr); } }
.ts-ctx-others ul { display: grid; gap: 0.9rem; }
.ts-ctx-others li { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; gap: 0.2rem 0.75rem; font-size: 0.9375rem; align-items: baseline; }
.ts-ctx-others .ts-meter { grid-column: 1 / -1; margin-block: 0; }
.ts-ctx-oname { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ts-ctx-opct { font-weight: 650; }
.ts-ctx-ost { color: var(--ts-muted); }
.ts-ctx-ost[data-status="handoff-soon"] { color: var(--ts-warn-text); font-weight: 650; }
.ts-ctx-ost[data-status="handoff-now"] { color: color-mix(in srgb, var(--ts-bad) 40%, var(--ts-fg)); font-weight: 650; }
.ts-ctx-oage { grid-column: 1 / -1; font-size: 0.8125rem; }
.ts-ctx-others li[data-status="handoff-now"] .ts-meter-fill { background: var(--ts-bad); }
.ts-ctx-others li[data-over="true"] .ts-ctx-opct { color: var(--ts-warn-text); font-weight: 700; }
.ts-ctx-others li[data-over="true"] .ts-meter-fill { background: var(--ts-warn); }
.ts-ctx-others li.ts-idle { opacity: 0.72; }
.ts-ctx-others li.ts-idle .ts-ctx-opct { font-weight: 500; }
.ts-ctx-others li.ts-idle .ts-meter-fill { background: var(--ts-fill); }
.ts-ctx-cap { display: block; font-size: 1rem; font-weight: 600; color: var(--ts-muted); margin-top: 0.35rem; }
.ts-ctx[data-status="idle"] .ts-ctx-status { color: var(--ts-muted); }
.ts-ctx-hot .ts-ctx-pct { font-size: 5rem; }
.ts-ctx-hot .ts-do { font-size: 1.25rem; }
.ts-ctx-pct { font-size: 4rem; line-height: 1; font-weight: 700; }
.ts-unit { font-size: 1.75rem; font-weight: 600; margin-left: 0.1rem; color: var(--ts-muted); }
.ts-ctx-status { font-size: 1.125rem; font-weight: 650; }
.ts-ctx[data-status="handoff-soon"] .ts-ctx-status { color: var(--ts-warn-text); }
.ts-ctx[data-status="handoff-now"] .ts-ctx-status { color: color-mix(in srgb, var(--ts-bad) 40%, var(--ts-fg)); } /* raw red is 4.3:1 on the card; lightened for 4.5+ */
.ts-ctx-nums { font-size: 0.9375rem; color: var(--ts-muted); }
.ts-meter { position: relative; height: 0.75rem; border-radius: 999px; background: var(--ts-track); overflow: hidden; margin-block: 0.25rem; }
.ts-meter-s { height: 0.5rem; }
.ts-meter-fill { position: absolute; inset: 0 auto 0 0; background: var(--ts-fill); border-radius: inherit; }
.ts-ctx[data-status="ok"] .ts-meter-fill { background: var(--ts-fg); }
.ts-ctx[data-status="handoff-soon"] .ts-meter-fill { background: var(--ts-warn); }
.ts-ctx[data-status="handoff-now"] .ts-meter-fill { background: var(--ts-bad); }
.ts-tick { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--ts-bg); }
/* usage */
.ts-toggle { display: inline-flex; border: 1px solid var(--ts-hair); border-radius: 999px; padding: 0.15rem; }
.ts-seg { font: inherit; font-size: 0.875rem; color: var(--ts-fg); background: transparent; border: 0; border-radius: 999px; padding: 0.4rem 1rem; min-height: 2.25rem; white-space: nowrap; cursor: pointer; transition: background-color 0.15s, color 0.15s; }
.ts-seg:hover { background: var(--ts-track); }
.ts-seg[aria-pressed="true"] { background: var(--ts-fg); color: var(--ts-bg); font-weight: 600; }
.ts-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(11rem, 1fr)); gap: 1rem 2rem; }
.ts-stats div { display: flex; flex-direction: column-reverse; gap: 0.2rem; justify-content: flex-end; }
.ts-stats dd { font-size: 2rem; line-height: 1.1; font-weight: 650; }
.ts-stats dd.ts-change { font-size: 1.5rem; line-height: 1.4; font-weight: 600; color: var(--ts-fg); } /* neutral: no threshold is defined for good or bad */
.ts-stats dt { color: var(--ts-muted); font-size: 0.875rem; }
.ts-bars-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr)); gap: 1.5rem 2.5rem; margin-top: 0.5rem; }
.ts-bars ul { display: grid; gap: 0.7rem; }
.ts-bars li { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 0.25rem 0.75rem; font-size: 0.875rem; }
.ts-bar-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ts-bar-val { font-weight: 600; }
.ts-bar { grid-column: 1 / -1; height: 0.375rem; border-radius: 999px; background: var(--ts-track); overflow: hidden; }
.ts-bar > span { display: block; height: 100%; background: var(--ts-fill); border-radius: inherit; }
/* tools */
.ts-toolhead { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.5rem 2rem; }
.ts-cce { font-size: 1.125rem; }
.ts-cce strong { font-size: 1.5rem; margin-inline: 0.25rem; }
.ts-two { display: grid; gap: 1.5rem; grid-template-columns: minmax(0, 1fr); }
@media (min-width: 1000px) { .ts-two { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
.ts-scroll { overflow-x: auto; border-radius: var(--ts-r-s); }
.ts-table { width: 100%; border-collapse: collapse; font-size: 0.9375rem; }
.ts-table th, .ts-table td { padding: 0.55rem 0.75rem; text-align: left; border-bottom: 1px solid var(--ts-hair); vertical-align: middle; }
.ts-table thead th { color: var(--ts-fg); font-weight: 600; font-size: 0.9375rem; white-space: nowrap; border-bottom-color: var(--ts-fg); }
.ts-table tbody th { font-weight: 600; max-width: 11rem; }
.ts-table .ts-num { text-align: right; white-space: nowrap; }
.ts-table :is(th, td):first-child { padding-left: 0; } .ts-table :is(th, td):last-child { padding-right: 0; }
.ts-table td.ts-num { position: relative; }
.ts-name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ts-bar-inline { display: inline-block; width: 3.5rem; height: 0.375rem; margin-right: 0.6rem; vertical-align: middle; }
.ts-how { font-size: 0.875rem; color: var(--ts-muted); }
.ts-page code { font-family: ui-monospace, monospace; font-size: 0.85em; color: var(--ts-fg); background: color-mix(in srgb, var(--ts-fg) 20%, transparent); border-radius: 0.25rem; padding: 0.05rem 0.3rem; overflow-wrap: anywhere; }
.ts-how summary { cursor: pointer; width: fit-content; padding-block: 0.25rem; }
.ts-how p { margin-top: 0.4rem; max-width: 70ch; line-height: 1.45; }
/* bottom row */
.ts-bottom { display: grid; gap: 2rem; grid-template-columns: minmax(0, 1fr); }
.ts-bottom > .ts-sec { border-top: 0 !important; padding-top: 0 !important; }
@media (min-width: 1000px) { .ts-bottom { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 2.5rem; } }
.ts-bottom { border-top: 1px solid var(--ts-hair); padding-top: 1.25rem; }
.ts-waste { display: grid; gap: 0; }
.ts-waste li { padding-block: 0.8rem; border-bottom: 1px solid var(--ts-hair); }
.ts-waste li:first-child { padding-top: 0; }
.ts-waste-top { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.25rem 0.75rem; }
.ts-waste-what { font-size: 0.9375rem; font-weight: 600; }
.ts-waste-tok { font-weight: 650; margin-left: auto; }
.ts-routes { display: grid; gap: 1.25rem; }
.ts-route { margin-bottom: 0.4rem; color: var(--ts-fg); }
.ts-win { display: grid; gap: 0.25rem; padding-block: 0.5rem; border-top: 1px solid var(--ts-hair); }
.ts-win-top { display: flex; justify-content: space-between; gap: 1rem; font-size: 0.9375rem; }
.ts-win-name { color: var(--ts-muted); }
.ts-win-used { font-weight: 650; }
/* notices */
.ts-note { font-size: 0.9375rem; line-height: 1.5; padding: 0.75rem 1rem; border: 1px solid var(--ts-hair); border-radius: var(--ts-r-s); max-width: 70ch; }
.ts-note[data-kind="error"], .ts-note[data-kind="unavailable"] { border-color: var(--ts-warn); }
.ts-note[data-kind="empty"], .ts-note[data-kind="ok"] { color: var(--ts-muted); border-style: dashed; }
.ts-page :is(button, .ts-scroll, summary):focus-visible { outline: 2px solid var(--ui-accent); outline-offset: 2px; }
.ts-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
@media (prefers-reduced-motion: reduce) { .ts-seg { transition: none; } }
@media (max-width: 640px) {
  .ts-page { gap: 1.5rem; }
  .ts-first-sec, .ts-ctx-sec { padding: 1.1rem; }
  .ts-first-title { font-size: 1.375rem; }
  .ts-h1 { font-size: 1.375rem; }
  .ts-ctx-pct, .ts-ctx-hot .ts-ctx-pct { font-size: 3.5rem; }
  .ts-first .ts-do, .ts-ctx-hot .ts-do { font-size: 1.0625rem; }
  .ts-toggle { flex: 1 1 100%; } .ts-seg { flex: 1; padding-inline: 0.5rem; }
}
`

const nf = new Intl.NumberFormat();
const full = (n) => (typeof n === "number" ? nf.format(n) : DASH);
const compact = (n) => {  // 98,600,000 -> "98.6M" (own formatter: Intl compact is locale-dependent, and K/M/B must read the same everywhere)
  if (typeof n !== "number") return DASH;
  const a = Math.abs(n), u = a >= 1e9 ? [1e9, "B"] : a >= 1e6 ? [1e6, "M"] : a >= 1e3 ? [1e3, "K"] : null;
  return u ? (Math.round((n / u[0]) * 10) / 10) + u[1] : nf.format(n);
};
const isNum = (v) => typeof v === "number" && isFinite(v);
const cls = (...a) => a.filter(Boolean).join(" ");
const cap1 = (s) => String(s).replace(/^./, (c) => c.toUpperCase());
// Server strings are untrusted display text: user-name paths become ~, and length is capped at 120.
const safe = (s) => {
  const t = String(s == null ? "" : s).replace(/[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s]+/gi, "~").replace(/\/(?:Users|home)\/[^/\s]+/g, "~");
  return t.length > 120 ? t.slice(0, 119) + "\u2026" : t;
};

// ---- data ----------------------------------------------------------------------------------------------
// phase: loading | failed (network/HTTP) | done. A payload's own `status` (error/unavailable) is handled by Async.
// Last payload per request, kept in memory for this window only (never written anywhere): reopening the tab paints
// it at once and revalidates, instead of showing "Loading" for data it had a moment ago. Bounded by the handful of
// section x scope URLs this page can request.
const lastPayload = new Map();
const LAST_MAX = 32;
const withParam = (url, kv) => url + (url.includes("?") ? "&" : "?") + kv;

// Which profile(s) a payload is for, as the server reported it (`scope`); null when it carries no scope.
const whoOf = (d) => (d && d.scope ? [d.scope.mode || "", d.scope.profile || "", (d.scope.profiles || []).join(",")].join(":") : null);
const seqOf = new Map();  // url -> newest request number: a late answer to an older request never overwrites a newer one

// `verified` is the scope this mount's own /context answer reported (null until then). Remembered payloads are painted
// only when they carry that same scope: the host can switch its active profile while this module stays loaded, and a
// URL alone does not say which profile its payload was for. `n` is the nonce a state answered for (-1: not yet).
function useApi(path, nonce, scope, wait, verified) {
  // No profile and no all=1: the server answers for this host's active profile. Combined is an explicit opt-in that the
  // server only honours when the host authorized it; the server reports the scope it used (payload.scope).
  const url = "/" + path + (scope === "combined" ? (path.includes("?") ? "&" : "?") + "scope=combined" : "");
  const [s, setS] = useState(() => ({ phase: "loading", data: null, error: null, scope, n: -1 }));
  useEffect(() => {
    let live = true;
    // A scope change (this profile <-> combined) drops the old report instead of showing it under the new label.
    setS((p) => ({ phase: "loading", data: (p.scope === scope && p.data) || null, error: null, scope, n: -1 }));
    if (wait) return () => { live = false; };  // a secondary section: fetched once the primary ones have answered
    const my = (seqOf.get(url) || 0) + 1;
    seqOf.set(url, my);
    const keep = (data) => {
      if (live || seqOf.get(url) === my) {  // an unmounted page still remembers its answer, unless a newer one exists
        lastPayload.delete(url);
        lastPayload.set(url, data);
        if (lastPayload.size > LAST_MAX) lastPayload.delete(lastPayload.keys().next().value);
      }
      if (live) setS({ phase: "done", data, error: null, scope, n: nonce });
    };
    const fail = (e) => live && setS((p) => ({ phase: "failed", data: p.data, error: String((e && e.message) || e), scope, n: nonce }));  // keeps `data` (stale)
    // The Refresh button asks for fresh data (refresh=1). Otherwise the server may answer at once with a payload it
    // computed earlier, marked `data_age_s`, while it recomputes in the background: show that, then ask again with
    // refresh=1, which joins the server's running recomputation (no second computation) and returns its result.
    rest(nonce > 0 ? withParam(url, "refresh=1") : url)
      .then((data) => {
        keep(data);
        if (live && data && typeof data.data_age_s === "number") return rest(withParam(url, "refresh=1")).then(keep);
      })
      .catch(fail);
    return () => { live = false; };
  }, [url, nonce, scope, wait]);
  if (!s.data && verified) {  // before this mount's own answer: the remembered payload, if it is for the verified scope
    const rem = lastPayload.get(url);
    if (rem && whoOf(rem) === verified) return { ...s, data: rem };
  }
  return s;
}

function Note({ kind, children }) {
  return h("p", { className: "ts-note", "data-kind": kind, role: kind === "error" ? "alert" : "status" }, children);
}

// One place for loading / failed / unavailable / error. `children(data)` renders only for a usable payload.
function Async({ res, children, label }) {
  const { phase, data, error } = res;
  if (phase === "failed" && !data) return h(Note, { kind: "error" }, "Could not reach TokenScope (" + error + "). Check that the tokenscope plugin is enabled for this agent.");
  if (!data) return h("p", { className: "ts-loading", role: "status" }, "Loading " + label + "\u2026");
  if (data.status === "unavailable") return h(Note, { kind: "unavailable" }, "TokenScope could not be loaded where the Hermes backend runs" + (data.issues && data.issues[0] ? " (" + safe(data.issues[0]) + ")" : "") + ", so this can\u2019t be read.");
  if (data.status === "error") return h(Note, { kind: "error" }, "This section could not be computed" + (data.issues && data.issues[0] ? " (" + safe(data.issues[0]) + ")" : "") + ".");
  if (phase === "failed") return h(Fragment, null, h(Note, { kind: "stale" }, "Showing older data" + (data.scope && data.scope.profile ? " for profile " + safe(data.scope.profile) : data.scope && data.scope.mode === "combined" ? " for the combined view" : "") + ", refresh failed."), children(data));
  return children(data);
}

function Section({ id, title, aside, children, className }) {
  return h("section", { className: cls("ts-sec", className), "aria-labelledby": "ts-" + id },
    h("header", { className: "ts-sec-head" }, h("h2", { id: "ts-" + id, className: "ts-h2" }, title), aside ? h("span", { className: "ts-aside" }, aside) : null),
    children);
}

// ---- What to do first ------------------------------------------------------------------------------------
const DAYS = 7;
// Evidence is a loose dict: known keys get plain-English labels, unknown scalars are humanised, never dropped silently.
const EVID = {
  home_folder_share_pct: (v) => [v + "%", "of usage is in home-folder chats"],
  weighted_units: (v) => [compact(v), "weighted units (proxy)"],
  tool: (v) => [v, "tool"],
  reread_tokens: (v) => [compact(v), "tokens re-read"],
  share_pct: (v) => [v + "%", "of all re-reads"],
  rebuilds: (v) => [full(v), "cache rebuilds"],
  cache_write_tokens: (v) => [compact(v), "tokens rewritten to cache"],
  worst_gap: (v) => [v, "longest idle gap"],
  files: (v) => [full(v), "files read repeatedly"],
  repeat_read_tokens: (v) => [compact(v), "tokens in repeat reads"],
  worst: (v) => [v, "most repeated"],
  results: (v) => [full(v), "oversized results"],
  result_tokens: (v) => [compact(v), "tokens (estimate)"],
  worst_tool: (v) => [v, "largest from"],
  context_tokens: (v) => [full(v), "tokens in the chat"],
  cap: (v) => [full(v), "context cap"],
  pct: (v) => [v + "%", "of the cap"],
  status: (v) => [v, "status"],
  profile: (v) => [v, "profile"],
};
const SKIP_EVID = new Set(["label", "threshold", "upper_bound"]);
function evidenceItems(ev) {
  return Object.keys(ev || {}).filter((k) => !SKIP_EVID.has(k) && ev[k] != null && typeof ev[k] !== "object" && typeof ev[k] !== "boolean")
    .map((k) => (EVID[k] ? EVID[k](ev[k]) : [ev[k], k.replace(/_/g, " ")])).map(([v, l]) => [typeof v === "string" ? safe(v) : v, safe(l)]);
}
// Measured = solid fill + tick; Estimate = dashed outline + tilde. They differ by shape and word, not by colour alone.
function Confidence({ kind }) {
  const measured = kind === "measured";
  return h("span", { className: "ts-conf", "data-kind": measured ? "measured" : "estimate",
    title: measured ? "Counted directly from the ledger" : "Derived from result sizes (chars/4) or an upper bound" },
  h("span", { "aria-hidden": "true" }, measured ? "\u2713 " : "\u2248 "), measured ? "Measured" : "Estimate");
}
const UpTo = ({ children }) => h(Fragment, null, h("span", { className: "ts-upto" }, "up to"), " ", children);
const UP_NOTE = "\u201cUp to\u201d is an upper-bound estimate (result size \u00d7 later turns). It can exceed your total usage, so read it as a ceiling, not a count.";
function Evidence({ ev }) {
  const upper = ev && ev.upper_bound;
  return h("dl", { className: "ts-ev" }, evidenceItems(ev).map(([v, l], i) =>
    h("div", { key: i }, h("dd", null, upper && l === "tokens re-read" ? h(UpTo, null, v) : v), h("dt", null, l))));
}
function Recommendations({ res, hideContext }) {
  return h(Async, { res, label: "recommendations" }, (d) => {
    const all = d.recommendations || [];
    const rs = all.filter((r) => !(hideContext && r.kind === "context"));  // the context card above already says it
    if (!rs.length) return h(Note, { kind: "ok" }, all.length ? "Nothing else stands out in the last " + d.days + " days." : "Nothing stands out in the last " + d.days + " days. No change is suggested.");
    const [first, ...rest] = rs;
    return h(Fragment, null,
      h("div", { className: "ts-first" },
        h("div", { className: "ts-first-top" }, h("span", { className: "ts-rank", "aria-hidden": "true" }, "1"), h(Confidence, { kind: first.confidence })),
        h("h3", { className: "ts-first-title" }, h("span", { className: "ts-sr" }, "Recommendation 1: "), safe(first.title)),
        h("p", { className: "ts-do" }, "Do this: ", safe(first.action)),
        h(Evidence, { ev: first.evidence }),
        first.evidence && first.evidence.upper_bound ? h("p", { className: "ts-fine" }, UP_NOTE) : null),
      rest.length ? h("ol", { className: "ts-rest", start: 2 }, rest.map((r, i) =>
        h("li", { key: r.rank },
          h("span", { className: "ts-rank ts-rank-s", "aria-hidden": "true" }, i + 2),
          h("div", null,
            h("div", { className: "ts-rest-top" }, h("h3", { className: "ts-rest-title" }, h("span", { className: "ts-sr" }, "Recommendation " + (i + 2) + ": "), safe(r.title)), h(Confidence, { kind: r.confidence })),
            h("p", { className: "ts-do ts-do-s" }, "Do this: ", safe(r.action)),
            h(Evidence, { ev: r.evidence }),
            r.evidence && r.evidence.upper_bound ? h("p", { className: "ts-fine" }, UP_NOTE) : null)))) : null,
      d.note ? h("p", { className: "ts-fine" }, cap1(safe(d.note)) + ". Last " + d.days + " days.") : null);
  });
}

const OPT_STATUS = { verified: "Verified", investigate: "Investigate", experiment: "Experiment first", observation: "Observation", collect_evidence: "Collect evidence" };
const OPT_LEVEL = { experimentally_verified: "Experimentally verified", observed: "Observed", inferred: "Inferred, cause not verified", simulated: "Simulated, not measured", insufficient_evidence: "Insufficient evidence" };
function Optimise({ res }) {
  return h(Async, { res, label: "evidence-based recommendations" }, (d) => {
    const fs = d.findings || [], cov = d.coverage || {};
    const head = h("p", { className: "ts-fine" }, cov.covered_days + " of " + cov.requested_days + " days observed" + (cov.retention_limited ? " (retention-limited)" : "") + ". Verified task outcomes: " + (cov.outcomes_joined || "none recorded") + ".");
    if (!fs.length) return h(Fragment, null, h(Note, { kind: "ok" }, d.conclusion === "no_data" ? "No calls recorded in the last " + d.days + " days." : "No sufficiently supported optimisation recommendation is available."), head);
    return h(Fragment, null, head,
      h("ol", { className: "ts-rest ts-opt" }, fs.map((f) => h("li", { key: f.id },
        h("span", { className: "ts-rank ts-rank-s", "aria-hidden": "true" }, f.priority),
        h("div", null,
          h("div", { className: "ts-rest-top" }, h("h3", { className: "ts-rest-title" }, h("span", { className: "ts-sr" }, "Finding " + f.priority + ": "), safe(f.title)),
            h("span", { className: "ts-conf", "data-kind": f.evidence_level === "observed" || f.evidence_level === "experimentally_verified" ? "measured" : "estimate" }, OPT_STATUS[f.status] || safe(f.status))),
          h("dl", { className: "ts-ev" }, [["Evidence", OPT_LEVEL[f.evidence_level] || f.evidence_level], f.scope ? ["Scope", f.scope] : null, f.impact ? ["Size", f.impact] : null, ["Verify by", f.verify]]
            .filter(Boolean).map(([l, v], i) => h("div", { key: i }, h("dd", null, safe(v)), h("dt", null, l)))),
          h("p", { className: "ts-do ts-do-s" }, "Consider: ", safe(f.action)),
          f.risk ? h("p", { className: "ts-fine" }, "Risk: " + safe(f.risk)) : null,
          (f.limitations || []).length ? h("p", { className: "ts-fine" }, "Limits: " + f.limitations.map((x) => safe(x)).join("; ")) : null,
          f.overlaps_with && f.overlaps_with.length ? h("p", { className: "ts-fine" }, "Shares sessions with " + f.overlaps_with.join(", ") + "; do not add their sizes.") : null,
          h("p", { className: "ts-fine" }, "Details: ", h("code", null, "tokenscope optimise --explain " + safe(f.id))))))),
      d.total > fs.length ? h("p", { className: "ts-fine" }, (d.total - fs.length) + " more: run tokenscope optimise --all") : null,
      h("p", { className: "ts-fine" }, cap1(safe(d.note)) + ". " + safe(d.label)));
  });
}

// ---- Context meter ---------------------------------------------------------------------------------------
// Cap and the soon/now thresholds come from the /context payload; nothing here knows what they are.
const CTX = { ok: "OK", "handoff soon": "Hand off soon", "handoff now": "Hand off now", idle: "Idle", unknown: "Unknown" };
const CTX_HELP = {
  ok: "Plenty of room in this chat.",
  unknown: "No recent chat with a measured context size.",
};
const isHot = (st) => st === "handoff soon" || st === "handoff now";
const STALE_S = 6 * 3600;  // fallback only; the payload's stale_s wins
// Age is computed here from started_at, so a cached or slow payload cannot freeze it (age_s is only the fallback).
const ageOf = (c) => (isNum(c.started_at) ? Math.max(0, Date.now() / 1000 - c.started_at) : isNum(c.age_s) ? c.age_s : null);
const span = (s) => { s = isNum(s) ? s : STALE_S; return s < 1800 ? Math.max(1, Math.round(s / 60)) + " minutes" : Math.round(s / 3600) + " hours"; };  // never "0 hours"
const isIdle = (c, d) => { const a = ageOf(c); return c.status === "idle" || (a != null && a > (isNum(d.stale_s) ? d.stale_s : STALE_S)); };
const stOf = (c, d) => (isIdle(c, d) ? "idle" : c.status);  // an idle chat never reports a hot state
const measured = (c) => c && isNum(c.pct) && isNum(c.context_tokens);
const mainChat = (d) => { const c = d && (d.chats || []).find((x) => measured(x) && !isIdle(x, d)); return c || null; };
const ago = (s) => (!isNum(s) ? "" : s < 90 ? "just now" : s < 5400 ? Math.round(s / 60) + " min ago" : s < 129600 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " days ago");
const who = (c) => (c.main ? "Your main chat" : "Profile " + safe(c.profile));

// Over 100%: the 160K cap is Hermes' compression cap, not a hard limit, so 1M-context models can pass it.
const capText = (c, d) => c.pct + "%" + (c.pct > 100 ? " of the " + compact(d.cap) + " cap" : "");
const CAP_NOTE = "Hermes compresses a chat as it nears this cap. It is not a hard limit, so models with a larger window can run past it.";

function Meter({ chat, d, label, small }) {
  const known = !!chat && isNum(chat.pct);
  const w = known ? Math.max(0, Math.min(100, chat.pct)) : 0;
  const marks = isNum(d.cap) && d.cap > 0 ? [d.handoff_soon, d.handoff_now].filter(isNum).map((t) => (100 * t) / d.cap) : [];
  return h("div", { className: cls("ts-meter", small && "ts-meter-s"), role: "meter", "aria-label": label, "aria-valuemin": 0, "aria-valuemax": 100,
    "aria-valuenow": known ? w : undefined, "aria-valuetext": known ? chat.pct + "% of the " + full(d.cap) + " token cap. " + (CTX[stOf(chat, d)] || stOf(chat, d)) : "unknown" },
  h("span", { className: "ts-meter-fill", style: { width: w + "%" } }),
  marks.map((m, i) => h("span", { key: i, className: "ts-tick", style: { left: m + "%" }, "aria-hidden": "true" })));
}

function OtherChat({ c, d }) {
  const idle = isIdle(c, d), st = stOf(c, d), a = ageOf(c);
  const when = a != null ? (idle ? "idle, last active " : "last call ") + ago(a) : idle ? "idle" : "";
  return h("li", { key: c.profile, className: cls(idle && "ts-idle"), "data-idle": idle, "data-over": !idle && measured(c) && c.pct > 100, "data-status": idle ? "idle" : String(st).replace(" ", "-") },
    h("span", { className: "ts-ctx-oname", title: safe(c.profile) }, safe(c.profile)),
    h("span", { className: "ts-ctx-opct" }, measured(c) ? capText(c, d) : DASH),
    idle ? null : h("span", { className: "ts-ctx-ost", "data-status": String(st).replace(" ", "-") }, CTX[st] || st),
    h(Meter, { chat: measured(c) ? c : null, d, label: "Context used in the " + safe(c.profile) + " chat" + (idle ? " (idle)" : ""), small: true }),
    when ? h("span", { className: "ts-fine ts-ctx-oage" }, when) : null);
}

function ContextMeter({ res }) {
  return h(Async, { res, label: "context" }, (d) => {
    const p = mainChat(d);
    const others = (d.chats || []).filter((c) => c !== p && c.profile);
    const list = others.length ? h("div", { className: "ts-ctx-others" }, h("h3", { className: "ts-h3" }, p ? "Other profiles\u2019 latest chats" : "Latest chats"),
      h("ul", null, others.map((c) => h(OtherChat, { key: c.profile, c, d })))) : null;
    if (!p) return h("div", { className: "ts-ctx", "data-status": others.length ? "idle" : "unknown" },
      h("div", { className: "ts-ctx-main" },
        h("p", { className: "ts-ctx-status" }, others.length ? "No chat active in the last " + span(d.stale_s) : CTX.unknown),
        h(Meter, { chat: null, d, label: "Context used in your main chat" }),
        h("p", { className: "ts-fine" }, others.length ? "Chats that have been idle that long are shown dimmed and never trigger a hand-off alert." : "Not measured yet. " + CTX_HELP.unknown)),
      list);
    const st = stOf(p, d), hot = isHot(st);
    const pc = (t) => (isNum(t) && isNum(d.cap) && d.cap > 0 ? Math.round((100 * t) / d.cap) : null);
    return h("div", { className: "ts-ctx", "data-status": String(st).replace(" ", "-"), "data-hot": hot },
      h("div", { className: "ts-ctx-main" },
        h("p", { className: "ts-ctx-who" }, h("strong", null, who(p)), p.main ? " (profile default)" : "", ageOf(p) != null ? " \u00b7 last call " + ago(ageOf(p)) : ""),
        h("p", { className: "ts-ctx-pct" }, p.pct, h("span", { className: "ts-unit" }, "%"), p.pct > 100 ? h("span", { className: "ts-ctx-cap" }, "of the " + compact(d.cap) + " cap") : null),
        h("p", { className: "ts-ctx-status" }, CTX[st] || st),
        h(Meter, { chat: p, d, label: "Context used in " + (p.main ? "your main chat" : "the " + safe(p.profile) + " chat") }),
        h("p", { className: "ts-ctx-nums" }, full(p.context_tokens) + " of " + full(d.cap) + " tokens"),
        p.pct > 100 ? h("p", { className: "ts-fine" }, CAP_NOTE) : null,
        hot ? h("p", { className: "ts-do" }, "Do this: ", st === "handoff now" ? (p.pct > 100 ? "Start a fresh chat now; this one is past the compression cap." : "Start a fresh chat now; this one is nearly full.") : "Write a handoff note, then continue in a fresh chat.")
          : h("p", { className: "ts-fine" }, CTX_HELP[st] || ""),
        pc(d.handoff_soon) != null ? h("p", { className: "ts-fine" }, "Hand off from " + pc(d.handoff_soon) + "% (" + compact(d.handoff_soon) + ")" +
          (pc(d.handoff_now) != null ? "; at once from " + pc(d.handoff_now) + "% (" + compact(d.handoff_now) + ")." : ".")) : null),
      list);
  });
}

// ---- Usage (24 hours / week) -----------------------------------------------------------------------------
function Bars({ title, rows, fmt }) {
  rows = rows.filter((r) => Array.isArray(r) && isNum(r[1]));
  return h("div", { className: "ts-bars" }, h("h3", { className: "ts-h3" }, safe(title)),
    rows.length ? h("ul", null, rows.map(([name, p], i) => h("li", { key: i },
      h("span", { className: "ts-bar-name", title: safe(name) }, safe(name)),
      h("span", { className: "ts-bar-val" }, fmt(p)),
      h("span", { className: "ts-bar", "aria-hidden": "true" }, h("span", { style: { width: Math.max(2, Math.min(100, p)) + "%" } }))))) : h("p", { className: "ts-fine" }, "Nothing recorded."));
}
function Usage({ res, period }) {
  return h(Async, { res, label: "usage" }, (d) => {
    const p = d[period];
    const day = period === "today";
    const win = day ? "last 24 hours" : "last " + d.week_days + " days";
    if (!p || !p.calls) return h(Note, { kind: "empty" }, "No model calls recorded in the " + win + ".");
    const before = day ? "the 24 hours before" : "the " + d.week_days + " days before";
    const change = isNum(p.change_pct) ? (p.change_pct > 0 ? "+" : p.change_pct < 0 ? "\u2212" : "") + Math.abs(p.change_pct) + "%" : DASH;
    const pctText = (v) => (v >= 1 ? Math.round(v) : "<1") + "%";
    return h(Fragment, null,
      h("p", { className: "ts-fine" }, "Showing the " + win + (isNum(p.prev_weighted) ? ", compared with " + before : "") + "."),
      h("dl", { className: "ts-stats" },
        h("div", null, h("dd", null, full(p.calls)), h("dt", null, "model calls")),
        h("div", null, h("dd", null, p.weighted == null ? "unknown" : compact(p.weighted)), h("dt", null, "weighted units ", h("span", { className: "ts-tag" }, "proxy, not billing"))),
        h("div", null, h("dd", { className: "ts-change" }, change),
          h("dt", null, isNum(p.prev_weighted) && isNum(p.weighted) ? "change: " + compact(p.weighted) + " vs " + compact(p.prev_weighted) + " in " + before : isNum(p.prev_weighted) ? "no change figure: usage unknown" : "no earlier data to compare"))),
      h("div", { className: "ts-bars-grid" },
        h(Bars, { title: "By model", rows: p.by_model || [], fmt: pctText }),
        h(Bars, { title: "By profile", rows: p.by_profile || [], fmt: pctText }),
        h(Bars, { title: "By project", rows: p.by_project || [], fmt: pctText })));
  });
}

// ---- Tools -----------------------------------------------------------------------------------------------
function ToolTable({ rows, nameKey, label }) {
  const top = rows.slice(0, 6);
  const max = Math.max(1, ...top.map((r) => r.reread_tokens || 0));
  if (!top.length) return h("p", { className: "ts-fine" }, "Nothing recorded.");
  return h("div", { className: "ts-scroll", tabIndex: 0, role: "region", "aria-label": label + " table" },
    h("table", { className: "ts-table" },
      h("thead", null, h("tr", null, h("th", { scope: "col" }, nameKey === "tool" ? "Tool" : "Command"), h("th", { scope: "col", className: "ts-num" }, "Calls"),
        h("th", { scope: "col", className: "ts-num" }, "Results ", h("span", { className: "ts-tag" }, "est.")), h("th", { scope: "col", className: "ts-num" }, "Re-read ", h("span", { className: "ts-tag" }, "estimate")))),
      h("tbody", null, top.map((r, i) => h("tr", { key: i },
        h("th", { scope: "row" }, h("span", { className: "ts-name", title: safe(r[nameKey]) }, safe(r[nameKey]))),
        h("td", { className: "ts-num" }, full(r.calls)),
        h("td", { className: "ts-num" }, compact(r.result_tokens)),
        h("td", { className: "ts-num" }, h("span", { className: "ts-bar ts-bar-inline", "aria-hidden": "true" }, h("span", { style: { width: Math.max(2, (100 * (r.reread_tokens || 0)) / max) + "%" } })),
          r.upper_bound ? h(UpTo, null, compact(r.reread_tokens)) : compact(r.reread_tokens)))))));
}
function Tools({ res }) {
  return h(Async, { res, label: "tools" }, (d) => {
    if (!d.tool_results) return h(Note, { kind: "empty" }, "No tool results recorded in the last " + d.days + " days.");
    return h(Fragment, null,
      h("div", { className: "ts-toolhead" },
        h("p", { className: "ts-cce" }, "CCE (code search) calls: ", h("strong", null, full(d.cce_calls)), h("span", { className: "ts-fine" }, " terminal " + full(d.cce_calls_terminal) + " \u00b7 MCP " + full(d.cce_calls_mcp))),
        h("p", { className: "ts-fine" }, "Re-read = result size \u00d7 later turns, so a big result costs again every turn. ", h("strong", null, "Up to"), " marks an upper bound: no context compression was seen to cap it, so these can add up to more than your total usage.")),
      h("div", { className: "ts-two" },
        h("div", null, h("h3", { className: "ts-h3" }, "Top tools by re-read"), h(ToolTable, { rows: d.tools || [], nameKey: "tool", label: "Tools" })),
        h("div", null, h("h3", { className: "ts-h3" }, "Terminal, by command"), h(ToolTable, { rows: d.terminal_families || [], nameKey: "family", label: "Terminal commands" }))),
      h("details", { className: "ts-how" }, h("summary", null, "How these are estimated"), h("p", null, safe(d.note)), h("p", null, safe(d.terminal_note))));
  });
}

// ---- Waste -----------------------------------------------------------------------------------------------
// `skip`: finding kinds that What to do first already lists, so the same item is never shown twice.
function Waste({ res, skip }) {
  return h(Async, { res, label: "waste findings" }, (d) => {
    const all = d.findings || [];
    const fs = all.filter((f) => !skip.has(f.kind));
    if (!all.length) return h(Note, { kind: "ok" }, "No waste patterns found in the last " + d.days + " days.");
    return h(Fragment, null,
      fs.length ? h("ul", { className: "ts-waste" }, fs.map((f, i) => h("li", { key: i },
        h("div", { className: "ts-waste-top" }, h("h3", { className: "ts-waste-what" }, cap1(safe(f.what))),
          h("span", { className: "ts-waste-tok" }, "\u2248\u2009" + compact(f.tokens) + " tokens"), f.heuristic ? h("span", { className: "ts-tag" }, "heuristic") : null),
        h("p", { className: "ts-fine" }, full(f.count) + (f.count === 1 ? " case" : " cases") + (f.worst ? ", worst: " + safe(f.worst) : "")),
        h("p", { className: "ts-do ts-do-s" }, "Fix: ", cap1(safe(f.fix)) + (/[.!]$/.test(safe(f.fix)) ? "" : ".")))))
        : null,
      fs.length ? h("details", { className: "ts-how" }, h("summary", null, "How these are estimated"), h("p", null, safe(d.estimate_note)), h("p", null, safe(d.heuristic_note))) : null);
  });
}
// true when the waste card has nothing of its own to show: it collapses to one line instead of a half-empty column
const wasteListed = (res, skip) => !!(res.data && res.data.status !== "error" && res.data.status !== "unavailable" && (res.data.findings || []).length &&
  (res.data.findings || []).every((f) => skip.has(f.kind)));

// ---- Subscription windows --------------------------------------------------------------------------------
const WIN = { "5h": "Last 5 hours", week: "Last 7 days" };
function Win({ k, w, reserve }) {
  if (!w || typeof w !== "object") return null;  // a null window is skipped, never read
  const lim = isNum(w.limit);
  const pc = isNum(w.pct_of_limit) ? w.pct_of_limit : null;
  return h("div", { className: "ts-win" },
    h("div", { className: "ts-win-top" }, h("span", { className: "ts-win-name" }, WIN[k] || k),
      h("span", { className: "ts-win-used" }, w.used == null ? "unknown" : (w.lower_bound ? "at least " : "") + compact(w.used), lim ? " of " + compact(w.limit) : "", pc != null ? " (" + (w.lower_bound ? "at least " : "") + Math.round(pc) + "%)" : "")),
    lim && pc != null ? h("div", { className: "ts-meter ts-meter-s", role: "meter", "aria-label": (WIN[k] || k) + " used", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.min(100, pc), "aria-valuetext": (w.lower_bound ? "at least " : "") + Math.round(pc) + "% of the limit" },
      h("span", { className: "ts-meter-fill", style: { width: Math.min(100, pc) + "%" } }),
      isNum(reserve) ? h("span", { className: "ts-tick", style: { left: (100 * (1 - reserve)) + "%" }, "aria-hidden": "true" }) : null) : null,
    lim ? h("p", { className: "ts-fine" }, (isNum(reserve) ? Math.round(reserve * 100) + "% is reserved for interactive use" : "Interactive reserve not reported") +
      (isNum(w.background_budget_pct) ? "; background work may use up to " + Math.round(w.background_budget_pct) + "%" : "") + ".")
      : h("p", { className: "ts-fine" }, "Highest seen in the last 7 days: " + (w.peak_in_data == null ? "unknown" : compact(w.peak_in_data)) + (isNum(w.pct_of_peak) ? "; now " + Math.round(w.pct_of_peak) + "% of that peak" : "") + "."));
}
function Windows({ res }) {
  return h(Async, { res, label: "subscription windows" }, (d) => {
    const names = Object.keys(d.routes || {});
    if (!names.length) return h(Note, { kind: "empty" }, "No routes with recorded usage.");
    const unknown = names.reduce((n, r) => n + Object.keys(d.routes[r] || {}).filter((k) => d.routes[r][k] && !isNum(d.routes[r][k].limit)).length, 0);
    return h(Fragment, null,
      h("ul", { className: "ts-routes" }, names.map((n) => h("li", { key: n }, h("h3", { className: "ts-h3 ts-route" }, h("span", { className: "ts-name", title: safe(n) }, safe(n))),
        Object.keys(d.routes[n] || {}).map((k) => h(Win, { key: k, k, w: d.routes[n][k], reserve: d.interactive_reserve }))))),
      unknown ? h("p", { className: "ts-fine" }, h("strong", null, "Limit unknown"), " for " + unknown + (unknown === 1 ? " window" : " windows") + ", so no percentage is shown. To set limits, add them to ",
        h("code", null, "tokenscope/limits.json"), " in your Hermes folder:") : null,
      unknown ? h("pre", { className: "ts-code", tabIndex: 0, "aria-label": "limits.json example" }, h("code", null, "{\"routes\": {\n  \"<route>\": {\"5h\": <units>, \"week\": <units>}\n}}")) : null,
      h("p", { className: "ts-fine" }, "Weighted units, proxy, not billing" + (d.label ? " (" + safe(d.label) + ")" : "") + ". Used = what this machine recorded in the window."));
  });
}

// ---- Page ------------------------------------------------------------------------------------------------
function Toggle({ value, onChange }) {
  const opts = [["today", "Last 24 hours"], ["week", "Last 7 days"]];
  return h("div", { className: "ts-toggle", role: "group", "aria-label": "Time range for usage" }, opts.map(([k, l]) =>
    h("button", { key: k, type: "button", className: "ts-seg", "aria-pressed": value === k, onClick: () => onChange(k) }, l)));
}

function ScopeToggle({ value, onChange }) {
  const opts = [["profile", "This profile"], ["combined", "Combined"]];
  return h("div", { className: "ts-toggle", role: "group", "aria-label": "Profiles to include" }, opts.map(([k, l]) =>
    h("button", { key: k, type: "button", className: "ts-seg", "aria-pressed": value === k, onClick: () => onChange(k) }, l)));
}

function scopeText(rec, ov) {
  const s = (ov.data && ov.data.scope) || (rec.data && rec.data.scope);
  if (!s) return [rec, ov].some((r) => r.phase === "loading") ? "" : "Scope not reported by the server. ";
  return s.mode === "combined" ? "Combined: " + (s.profiles || []).map((n) => safe(n)).join(", ") + " (authorized by this host). "
    : "Profile " + safe(s.profile) + " only. ";
}

function TokenScopePage() {
  const [period, setPeriod] = useState("week");  // matches the 7-day recommendations, tools and waste below
  const [nonce, setNonce] = useState(0);
  const [scope, setScope] = useState("profile");  // "combined" only by the user's choice, and only offered when the host allows it
  // Primary sections first: the live context meter, usage and windows read only the ledger and answer in well under a
  // second at any size. The four analytics behind the tool-result scan start when those have answered, so on a large
  // history they never queue the first paint behind seconds of CPU-bound work in the same server process (Python
  // threads share one interpreter lock: seven concurrent requests made the cheapest one as slow as the slowest).
  const ctx = useApi("context", nonce, scope);
  const verified = ctx.n === nonce && ctx.phase === "done" ? whoOf(ctx.data) : null;
  const ov = useApi("overview?days=" + DAYS, nonce, scope, false, verified), win = useApi("windows", nonce, scope, false, verified);
  // Answered for this nonce (data or failure), not merely "not loading": a phase that flips back to loading on Refresh
  // would let the analytics fire, cancel and fire again.
  const held = ![ctx, ov, win].every((r) => r.n === nonce && r.phase !== "loading");
  const rec = useApi("recommendations?days=" + DAYS, nonce, scope, held, verified), tools = useApi("tools?days=" + DAYS, nonce, scope, held, verified);
  const waste = useApi("waste?days=" + DAYS, nonce, scope, held, verified), opt = useApi("optimise?days=" + DAYS, nonce, scope, held, verified);
  const busy = [rec, ctx, ov, tools, waste, win, opt].some((r) => r.phase === "loading");
  const combinedOk = scope === "combined" || [rec, ov].some((r) => r.data && r.data.scope && r.data.scope.combined_available);
  const refresh = useCallback(() => setNonce((n) => n + 1), []);
  const unavailable = [rec, ov].every((r) => r.data && r.data.status === "unavailable");
  const main = ctx.data && ctx.data.status !== "error" && ctx.data.status !== "unavailable" ? mainChat(ctx.data) : null;
  const hot = !!main && isHot(main.status);
  const ctxOk = !!ctx.data && ctx.data.status !== "error" && ctx.data.status !== "unavailable";  // the live meter is the only source of the context rec  // a hand-off is the top-line signal: the meter leads, and its card replaces the duplicate recommendation
  const skip = new Set((rec.data && rec.data.recommendations || []).map((r) => r.kind));

  const ctxSec = h(Section, { key: "ctx", id: "ctx", title: "Context used in your chats", aside: "Latest chat per profile; idle after " + span(ctx.data && ctx.data.stale_s), className: cls("ts-ctx-sec", hot && "ts-ctx-hot") }, h(ContextMeter, { res: ctx }));
  const firstSec = h(Section, { key: "first", id: "first", title: "What to do first", aside: "Last " + DAYS + " days", className: "ts-first-sec" }, h(Recommendations, { res: rec, hideContext: ctxOk }));

  return h("div", { className: "ts-root" }, h("div", { className: "ts-page", "aria-busy": busy },
    h("header", { className: "ts-head" },
      h("div", null, h("h1", { className: "ts-h1" }, "Where your Hermes usage goes (proxy)"),
        h("p", { className: "ts-sub" }, scopeText(rec, ov) + "Figures are weighted units or estimates, never a bill.")),
      h("div", { className: "ts-actions" }, combinedOk ? h(ScopeToggle, { value: scope, onChange: setScope }) : null, h(Button, { onClick: refresh, disabled: busy, "aria-label": "Refresh all sections" }, busy ? "Refreshing\u2026" : "Refresh"))),
    unavailable ? h(Note, { kind: "unavailable" }, "TokenScope could not be loaded by the Hermes backend, so nothing below can be read. See docs/dashboard.md (install).") : null,
    h("div", { className: cls("ts-top", hot && "ts-top-hot") }, hot ? [ctxSec, firstSec] : [firstSec, ctxSec]),
    h(Section, { id: "opt", title: "What to change, and how to verify it", aside: "tokenscope optimise \u00b7 last " + DAYS + " days" }, h(Optimise, { res: opt })),
    h(Section, { id: "usage", title: "Usage", aside: h("span", { className: "ts-aside-group" }, h("span", { className: "ts-aside-note" }, "Switches this section only. Tools, waste and windows below always cover the last " + DAYS + " days."), h(Toggle, { value: period, onChange: setPeriod })) }, h(Usage, { res: ov, period })),
    h(Section, { id: "tools", title: "Tools that get re-read", aside: "Last " + DAYS + " days" }, h(Tools, { res: tools })),
    wasteListed(waste, skip) ? h("p", { className: "ts-oneline" }, h("strong", null, "Other waste found: "), "none beyond what is listed under What to do first (last " + DAYS + " days).") : null,
    h("div", { className: cls("ts-bottom", wasteListed(waste, skip) && "ts-bottom-one") },
      wasteListed(waste, skip) ? null : h(Section, { id: "waste", title: "Other waste found", aside: "Last " + DAYS + " days" }, h(Waste, { res: waste, skip })),
      h(Section, { id: "win", title: "Subscription windows", aside: "Rolling 5 hours and 7 days" }, h(Windows, { res: win })))));
}

export default {
  id: 'tokenscope',
  name: 'TokenScope',
  description: 'Where your Hermes usage goes (a proxy, not billing) and what to change first. Page and sidebar row under Kanban.',
  register(ctx) {
    rest = (path) => ctx.rest(path)
    const style = document.createElement('style')
    style.id = STYLE_ID
    style.textContent = CSS
    document.head.appendChild(style)
    ctx.onDispose(() => style.remove())
    ctx.registerMany([
      { id: 'page', area: 'routes', title: 'TokenScope', data: { path: '/tokenscope' }, render: () => h(TokenScopePage) },
      // Kanban's row is order 50; the registry sorts ascending, so 51 lands directly beneath it.
      { id: 'nav', area: 'sidebar.nav', order: 51, data: { codicon: 'graph', label: 'TokenScope', path: '/tokenscope' } }
    ])
  }
}
