(function () {
  "use strict";
  // TokenScope v2 tab. Plain IIFE against the host SDK: no build step, no bundled React.
  // Reads the JSON routes in docs/dashboard-v2-api.md. Every number is a proxy or an estimate and says so.
  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;

  const React = SDK.React;
  const { useState, useEffect, useCallback } = SDK.hooks;
  const { Button } = SDK.components;
  const h = React.createElement;
  const API = "/api/plugins/tokenscope/";
  const DASH = "\u2014";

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

  // ---- data ----------------------------------------------------------------------------------------------
  // phase: loading | failed (network/HTTP) | done. A payload's own `status` (error/unavailable) is handled by Async.
  // Last payload per request, kept in memory for this page only (never written anywhere): returning to the tab paints
  // it at once and revalidates. Bounded by the handful of section x scope URLs this page can request.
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
      // Refresh asks for fresh data (refresh=1). Otherwise the server may answer at once with a payload it computed
      // earlier, marked `data_age_s`, while it recomputes in the background: show that, then ask again with refresh=1,
      // which joins the server's running recomputation (no second computation) and returns its result.
      const get = (u) => SDK.fetchJSON(API + u.slice(1));
      get(nonce > 0 ? withParam(url, "refresh=1") : url)
        .then((data) => {
          keep(data);
          if (live && data && typeof data.data_age_s === "number") return get(withParam(url, "refresh=1")).then(keep);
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
    if (phase === "failed" && !data) return h(Note, { kind: "error" }, "Could not reach the dashboard (" + error + ").");
    if (!data) return h("p", { className: "ts-loading", role: "status" }, "Loading " + label + "\u2026");
    if (data.status === "unavailable") return h(Note, { kind: "unavailable" }, "TokenScope could not be loaded where the dashboard runs" + (data.issues && data.issues[0] ? " (" + data.issues[0] + ")" : "") + ", so this can\u2019t be read.");
    if (data.status === "error") return h(Note, { kind: "error" }, "This section could not be computed" + (data.issues && data.issues[0] ? " (" + data.issues[0] + ")" : "") + ".");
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
      .map((k) => (EVID[k] ? EVID[k](ev[k]) : [String(ev[k]), k.replace(/_/g, " ")]));
  }
  // Measured = solid fill + tick; Estimate = dashed outline + tilde. They differ by shape and word, not by colour alone.
  function Confidence({ kind }) {
    const measured = kind === "measured";
    return h("span", { className: "ts-conf", "data-kind": measured ? "measured" : "estimate",
      title: measured ? "Counted directly from the ledger" : "Derived from result sizes (chars/4) or an upper bound" },
    h("span", { "aria-hidden": "true" }, measured ? "\u2713 " : "\u2248 "), measured ? "Measured" : "Estimate");
  }
  const UpTo = ({ children }) => h(React.Fragment, null, h("span", { className: "ts-upto" }, "up to"), " ", children);
  const UP_NOTE = "\u201cUp to\u201d is an upper-bound estimate (result size \u00d7 later turns). It can exceed your total usage, so read it as a ceiling, not a count.";
  function Evidence({ ev }) {
    const upper = ev && ev.upper_bound;
    return h("dl", { className: "ts-ev" }, evidenceItems(ev).map(([v, l], i) =>
      h("div", { key: i }, h("dd", null, upper && l === "tokens re-read" ? h(UpTo, null, v) : v), h("dt", null, l))));
  }
  const OPT_STATUS = { verified: "Verified", investigate: "Investigate", experiment: "Experiment first", observation: "Observation", collect_evidence: "Collect evidence" };
  const OPT_LEVEL = { experimentally_verified: "Experimentally verified", observed: "Observed", inferred: "Inferred, cause not verified", simulated: "Simulated, not measured", insufficient_evidence: "Insufficient evidence" };
  function Optimise({ res }) {
    return h(Async, { res, label: "evidence-based recommendations" }, (d) => {
      const fs = d.findings || [], cov = d.coverage || {};
      const head = h("p", { className: "ts-fine" }, cov.covered_days + " of " + cov.requested_days + " days observed" + (cov.retention_limited ? " (retention-limited)" : "") + ". Verified task outcomes: " + (cov.outcomes_joined || "none recorded") + ".");
      if (!fs.length) return h(React.Fragment, null, h(Note, { kind: "ok" }, d.conclusion === "no_data" ? "No calls recorded in the last " + d.days + " days." : "No sufficiently supported optimisation recommendation is available."), head);
      return h(React.Fragment, null, head,
        h("ol", { className: "ts-rest ts-opt" }, fs.map((f) => h("li", { key: f.id },
          h("span", { className: "ts-rank ts-rank-s", "aria-hidden": "true" }, f.priority),
          h("div", null,
            h("div", { className: "ts-rest-top" }, h("h3", { className: "ts-rest-title" }, h("span", { className: "ts-sr" }, "Finding " + f.priority + ": "), (f.title)),
              h("span", { className: "ts-conf", "data-kind": f.evidence_level === "observed" || f.evidence_level === "experimentally_verified" ? "measured" : "estimate" }, OPT_STATUS[f.status] || (f.status))),
            h("dl", { className: "ts-ev" }, [["Evidence", OPT_LEVEL[f.evidence_level] || f.evidence_level], f.scope ? ["Scope", f.scope] : null, f.impact ? ["Size", f.impact] : null, ["Verify by", f.verify]]
              .filter(Boolean).map(([l, v], i) => h("div", { key: i }, h("dd", null, (v)), h("dt", null, l)))),
            h("p", { className: "ts-do ts-do-s" }, "Consider: ", (f.action)),
            f.risk ? h("p", { className: "ts-fine" }, "Risk: " + (f.risk)) : null,
            (f.limitations || []).length ? h("p", { className: "ts-fine" }, "Limits: " + f.limitations.map((x) => (x)).join("; ")) : null,
            f.overlaps_with && f.overlaps_with.length ? h("p", { className: "ts-fine" }, "Shares sessions with " + f.overlaps_with.join(", ") + "; do not add their sizes.") : null,
            h("p", { className: "ts-fine" }, "Details: ", h("code", null, "tokenscope optimise --explain " + (f.id))))))),
        d.total > fs.length ? h("p", { className: "ts-fine" }, (d.total - fs.length) + " more: run tokenscope optimise --all") : null,
        h("p", { className: "ts-fine" }, cap1((d.note)) + ". " + (d.label)));
    });
  }
  function Recommendations({ res, hideContext }) {
    return h(Async, { res, label: "recommendations" }, (d) => {
      const all = d.recommendations || [];
      const rs = all.filter((r) => !(hideContext && r.kind === "context"));  // the context card above already says it
      if (!rs.length) return h(Note, { kind: "ok" }, all.length ? "Nothing else stands out in the last " + d.days + " days." : "Nothing stands out in the last " + d.days + " days. No change is suggested.");
      const [first, ...rest] = rs;
      return h(React.Fragment, null,
        h("div", { className: "ts-first" },
          h("div", { className: "ts-first-top" }, h("span", { className: "ts-rank", "aria-hidden": "true" }, "1"), h(Confidence, { kind: first.confidence })),
          h("h3", { className: "ts-first-title" }, h("span", { className: "ts-sr" }, "Recommendation 1: "), first.title),
          h("p", { className: "ts-do" }, "Do this: ", first.action),
          h(Evidence, { ev: first.evidence }),
          first.evidence && first.evidence.upper_bound ? h("p", { className: "ts-fine" }, UP_NOTE) : null),
        rest.length ? h("ol", { className: "ts-rest", start: 2 }, rest.map((r, i) =>
          h("li", { key: r.rank },
            h("span", { className: "ts-rank ts-rank-s", "aria-hidden": "true" }, i + 2),
            h("div", null,
              h("div", { className: "ts-rest-top" }, h("h3", { className: "ts-rest-title" }, h("span", { className: "ts-sr" }, "Recommendation " + (i + 2) + ": "), r.title), h(Confidence, { kind: r.confidence })),
              h("p", { className: "ts-do ts-do-s" }, "Do this: ", r.action),
              h(Evidence, { ev: r.evidence }),
              r.evidence && r.evidence.upper_bound ? h("p", { className: "ts-fine" }, UP_NOTE) : null)))) : null,
        d.note ? h("p", { className: "ts-fine" }, cap1(d.note) + ". Last " + d.days + " days.") : null);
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
  const who = (c) => (c.main ? "Your main chat" : "Profile " + c.profile);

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
      h("span", { className: "ts-ctx-oname", title: c.profile }, c.profile),
      h("span", { className: "ts-ctx-opct" }, measured(c) ? capText(c, d) : DASH),
      idle ? null : h("span", { className: "ts-ctx-ost", "data-status": String(st).replace(" ", "-") }, CTX[st] || st),
      h(Meter, { chat: measured(c) ? c : null, d, label: "Context used in the " + c.profile + " chat" + (idle ? " (idle)" : ""), small: true }),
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
          h(Meter, { chat: p, d, label: "Context used in " + (p.main ? "your main chat" : "the " + p.profile + " chat") }),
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
    return h("div", { className: "ts-bars" }, h("h3", { className: "ts-h3" }, title),
      rows.length ? h("ul", null, rows.map(([name, p], i) => h("li", { key: i },
        h("span", { className: "ts-bar-name", title: name }, name),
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
      return h(React.Fragment, null,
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
          h("th", { scope: "row" }, h("span", { className: "ts-name", title: r[nameKey] }, r[nameKey])),
          h("td", { className: "ts-num" }, full(r.calls)),
          h("td", { className: "ts-num" }, compact(r.result_tokens)),
          h("td", { className: "ts-num" }, h("span", { className: "ts-bar ts-bar-inline", "aria-hidden": "true" }, h("span", { style: { width: Math.max(2, (100 * (r.reread_tokens || 0)) / max) + "%" } })),
            r.upper_bound ? h(UpTo, null, compact(r.reread_tokens)) : compact(r.reread_tokens)))))));
  }
  function Tools({ res }) {
    return h(Async, { res, label: "tools" }, (d) => {
      if (!d.tool_results) return h(Note, { kind: "empty" }, "No tool results recorded in the last " + d.days + " days.");
      return h(React.Fragment, null,
        h("div", { className: "ts-toolhead" },
          h("p", { className: "ts-cce" }, "CCE (code search) calls: ", h("strong", null, full(d.cce_calls)), h("span", { className: "ts-fine" }, " terminal " + full(d.cce_calls_terminal) + " \u00b7 MCP " + full(d.cce_calls_mcp))),
          h("p", { className: "ts-fine" }, "Re-read = result size \u00d7 later turns, so a big result costs again every turn. ", h("strong", null, "Up to"), " marks an upper bound: no context compression was seen to cap it, so these can add up to more than your total usage.")),
        h("div", { className: "ts-two" },
          h("div", null, h("h3", { className: "ts-h3" }, "Top tools by re-read"), h(ToolTable, { rows: d.tools || [], nameKey: "tool", label: "Tools" })),
          h("div", null, h("h3", { className: "ts-h3" }, "Terminal, by command"), h(ToolTable, { rows: d.terminal_families || [], nameKey: "family", label: "Terminal commands" }))),
        h("details", { className: "ts-how" }, h("summary", null, "How these are estimated"), h("p", null, d.note), h("p", null, d.terminal_note)));
    });
  }

  // ---- Waste -----------------------------------------------------------------------------------------------
  // `skip`: finding kinds that What to do first already lists, so the same item is never shown twice.
  function Waste({ res, skip }) {
    return h(Async, { res, label: "waste findings" }, (d) => {
      const all = d.findings || [];
      const fs = all.filter((f) => !skip.has(f.kind));
      if (!all.length) return h(Note, { kind: "ok" }, "No waste patterns found in the last " + d.days + " days.");
      return h(React.Fragment, null,
        fs.length ? h("ul", { className: "ts-waste" }, fs.map((f, i) => h("li", { key: i },
          h("div", { className: "ts-waste-top" }, h("h3", { className: "ts-waste-what" }, cap1(f.what)),
            h("span", { className: "ts-waste-tok" }, "\u2248\u2009" + compact(f.tokens) + " tokens"), f.heuristic ? h("span", { className: "ts-tag" }, "heuristic") : null),
          h("p", { className: "ts-fine" }, full(f.count) + (f.count === 1 ? " case" : " cases") + (f.worst ? ", worst: " + f.worst : "")),
          h("p", { className: "ts-do ts-do-s" }, "Fix: ", cap1(f.fix) + (/[.!]$/.test(f.fix) ? "" : ".")))))
          : null,
        fs.length ? h("details", { className: "ts-how" }, h("summary", null, "How these are estimated"), h("p", null, d.estimate_note), h("p", null, d.heuristic_note)) : null);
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
      return h(React.Fragment, null,
        h("ul", { className: "ts-routes" }, names.map((n) => h("li", { key: n }, h("h3", { className: "ts-h3 ts-route" }, h("span", { className: "ts-name", title: n }, n)),
          Object.keys(d.routes[n] || {}).map((k) => h(Win, { key: k, k, w: d.routes[n][k], reserve: d.interactive_reserve }))))),
        unknown ? h("p", { className: "ts-fine" }, h("strong", null, "Limit unknown"), " for " + unknown + (unknown === 1 ? " window" : " windows") + ", so no percentage is shown. To set limits, add them to ",
          h("code", null, "tokenscope/limits.json"), " in your Hermes folder:") : null,
        unknown ? h("pre", { className: "ts-code", tabIndex: 0, "aria-label": "limits.json example" }, h("code", null, "{\"routes\": {\n  \"<route>\": {\"5h\": <units>, \"week\": <units>}\n}}")) : null,
        h("p", { className: "ts-fine" }, "Weighted units, " + (d.label || "proxy, not billing") + ". Used = what this machine recorded in the window."));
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
    return s.mode === "combined" ? "Combined: " + (s.profiles || []).map((n) => n).join(", ") + " (authorized by this host). "
      : "Profile " + s.profile + " only. ";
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

    return h("div", { className: "ts-page", "aria-busy": busy },
      h("header", { className: "ts-head" },
        h("div", null, h("h1", { className: "ts-h1" }, "Where your Hermes usage goes (proxy)"),
          h("p", { className: "ts-sub" }, scopeText(rec, ov) + "Figures are weighted units or estimates, never a bill.")),
        h("div", { className: "ts-actions" }, combinedOk ? h(ScopeToggle, { value: scope, onChange: setScope }) : null, h(Button, { onClick: refresh, disabled: busy, "aria-label": "Refresh all sections" }, busy ? "Refreshing\u2026" : "Refresh"))),
      unavailable ? h(Note, { kind: "unavailable" }, "TokenScope could not be loaded by the dashboard process, so nothing below can be read. See docs/dashboard.md (install).") : null,
      h("div", { className: cls("ts-top", hot && "ts-top-hot") }, hot ? [ctxSec, firstSec] : [firstSec, ctxSec]),
      h(Section, { id: "opt", title: "What to change, and how to verify it", aside: "tokenscope optimise \u00b7 last " + DAYS + " days" }, h(Optimise, { res: opt })),
      h(Section, { id: "usage", title: "Usage", aside: h("span", { className: "ts-aside-group" }, h("span", { className: "ts-aside-note" }, "Switches this section only. Tools, waste and windows below always cover the last " + DAYS + " days."), h(Toggle, { value: period, onChange: setPeriod })) }, h(Usage, { res: ov, period })),
      h(Section, { id: "tools", title: "Tools that get re-read", aside: "Last " + DAYS + " days" }, h(Tools, { res: tools })),
      wasteListed(waste, skip) ? h("p", { className: "ts-oneline" }, h("strong", null, "Other waste found: "), "none beyond what is listed under What to do first (last " + DAYS + " days).") : null,
      h("div", { className: cls("ts-bottom", wasteListed(waste, skip) && "ts-bottom-one") },
        wasteListed(waste, skip) ? null : h(Section, { id: "waste", title: "Other waste found", aside: "Last " + DAYS + " days" }, h(Waste, { res: waste, skip })),
        h(Section, { id: "win", title: "Subscription windows", aside: "Rolling 5 hours and 7 days" }, h(Windows, { res: win }))));
  }

  window.__HERMES_PLUGINS__.register("tokenscope", TokenScopePage);
})();
