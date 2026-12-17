// TokenScope standalone dashboard. No dependencies, no external requests; every value reaches the DOM through
// textContent or setAttribute (no HTML strings are ever parsed). Unknown (null) is rendered as "not reported", never as 0.
const NS = 'http://www.w3.org/2000/svg';
const q = new URLSearchParams(location.search);
// The token is read from the URL once, kept in sessionStorage (so a reload in this tab works) and removed from the
// address bar, so it never lands in the browser's (possibly synced) history.
const TOKEN = (() => {
  let t = q.get('token') || '';
  try { if (t) sessionStorage.setItem('tokenscope-token', t); else t = sessionStorage.getItem('tokenscope-token') || ''; } catch { /* storage blocked: the URL token only */ }
  if (q.has('token')) { q.delete('token'); history.replaceState(null, '', location.pathname + (q.toString() ? '?' + q : '')); }
  return t;
})();
const DAY_CHOICES = [1, 7, 14, 30, 90];
const clampDays = (v, dflt = 7) => { const n = Math.trunc(Number(v)); return v !== null && v !== '' && Number.isFinite(n) ? Math.min(90, Math.max(1, n)) : dflt; };
const state = { source: q.get('source') || '', days: clampDays(q.get('days')), sources: [], ctl: null };
const observers = new Map();  // one ResizeObserver per chart slot, disconnected when the chart is re-rendered
function observe(slot, wrap, draw) {
  if (observers.has(slot)) observers.get(slot).disconnect();
  const ro = new ResizeObserver(() => { clearTimeout(draw.t); draw.t = setTimeout(draw, 80); });
  ro.observe(wrap);
  observers.set(slot, ro);
}
const labels = new Map();

// ---- tiny DOM + formatting helpers ----
function el(tag, cls, ...kids) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  for (const k of kids) if (k != null && k !== false) n.append(k);
  return n;
}
function svg(tag, attrs = {}, text) {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text != null) n.textContent = text;
  return n;
}
const compact = (n) => {
  if (n == null) return null;
  const a = Math.abs(n);
  if (a >= 1e9) return (n / 1e9).toFixed(a >= 1e10 ? 0 : 1) + 'B';
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 0 : 1) + 'M';
  if (a >= 1e3) return (n / 1e3).toFixed(a >= 1e4 ? 0 : 1) + 'K';
  return String(Math.round(n));
};
const exact = (n) => (n == null ? 'not reported' : new Intl.NumberFormat().format(n));
function num(n, { pct = false, full = false } = {}) {
  const s = el('span', 'num');
  if (n == null) { s.className = 'num unk'; s.textContent = '\u2013'; s.title = 'not reported'; s.setAttribute('aria-label', 'not reported'); return s; }
  s.textContent = pct ? Math.round(n * 100) + '%' : full ? exact(n) : compact(n);
  s.title = pct ? (n * 100).toFixed(1) + '%' : exact(n);
  return s;
}
const tag = (kind, text) => { const t = el('span', 'tag ' + kind); t.append(el('i'), text || (kind === 'm' ? 'measured' : 'estimate')); return t; };
const label = (id) => labels.get(id) || id;
const day = (iso) => (iso || '').slice(0, 10);
const titled = (s) => String(s).replace(/_/g, ' ');

function share(pct) {
  const b = el('div', 'bar'), f = el('span');
  f.style.width = Math.max(0, Math.min(100, pct)) + '%';
  b.append(f);
  return el('div', 'share', b, Object.assign(el('span', 'num'), { textContent: Math.round(pct) + '%' }));
}

// ---- API ----
async function api(route, extra = {}, signal) {
  const p = new URLSearchParams(extra);
  if (state.source) p.set('source', state.source);
  const res = await fetch(`/api/${route}?${p}`, { headers: { 'X-TokenScope-Token': TOKEN }, signal, cache: 'no-store' });
  let body = null;
  try { body = await res.json(); } catch { /* keep null */ }
  if (res.status === 403) return { status: 'error', issues: ['this page\'s token was rejected: reopen the URL that tokenscope dashboard printed'] };
  return body || { status: 'error', issues: ['no response'] };
}

// ---- section scaffolding ----
const SECTIONS = {
  look: document.getElementById('sec-look'), head: document.getElementById('sec-head'), usage: document.getElementById('sec-usage'),
  trend: document.getElementById('sec-trend'), sessions: document.getElementById('sec-sessions'), context: document.getElementById('sec-context'),
  anoms: document.getElementById('sec-anoms'),
};
const bodyOf = (s) => (s === SECTIONS.head ? s : s.querySelector('.body'));

function skeleton(sec, rows = 4) {
  const b = bodyOf(sec);
  b.replaceChildren(...Array.from({ length: rows }, (_, i) => el('div', 'skel' + (i % 2 ? ' w80' : '') + (i === 0 ? ' tall' : ''))));
}
function settle(sec, ...nodes) {
  bodyOf(sec).replaceChildren(...nodes);
  sec.removeAttribute('aria-busy');
}
function busy(sec) { sec.setAttribute('aria-busy', 'true'); }

function stateBox(title, text, cmds = []) {
  const box = el('div', 'state', el('b', '', title), el('p', '', text));
  if (cmds.length) box.append(el('div', 'cmds', ...cmds.map((c) => el('code', 'cmd', c))));
  return box;
}
const GET_DATA = ['tokenscope ingest claude-code', 'tokenscope ingest codex'];

function problem(data, what, retry) {
  if (data.status === 'missing') return stateBox('No ledger for this scope', 'Nothing has been recorded here yet. Import usage first:', GET_DATA);
  const box = stateBox(`${what} could not be loaded`, (data.issues || ['unknown error']).join('; '));
  const b = el('button', 'btn', 'Retry');
  b.type = 'button';
  b.addEventListener('click', retry);
  box.append(b);
  return box;
}

// One section: await its routes (shared per refresh through `get`), paint when they are in. The first route is the
// section's own data and must be ok; the others only enrich it (null when they failed).
function section(name, routes, render, what, get, ctl) {
  const sec = SECTIONS[name];
  return Promise.all(routes.map((r) => get(...r))).then((res) => {
    if (ctl.signal.aborted) return;
    const [main, ...rest] = res;
    for (const r of res) if (r && r.data_age_s != null) noteAge(r.data_age_s);
    try {
      if (!main || main.status !== 'ok') settle(sec, problem(main || { status: 'error', issues: ['no response'] }, what, () => refreshAll(true)));
      else render(main, ...rest.map((r) => (r && r.status === 'ok' ? r : null)));
    } catch { settle(sec, problem({ status: 'error', issues: ['unexpected data shape'] }, what, () => refreshAll(true))); }
    sec.removeAttribute('aria-busy');
  });
}
let oldest = 0;
function noteAge(s) { oldest = Math.max(oldest, s); document.getElementById('age').textContent = `cached ${oldest}s ago`; }

// ---- sections ----
function renderLook(opt, rec) {
  const sec = SECTIONS.look;
  const items = [];
  const ctxRec = (rec.recommendations || []).find((r) => r.kind === 'context');
  if (ctxRec) items.push({ title: ctxRec.title, level: ctxRec.confidence, impact: evidence(ctxRec.evidence), action: ctxRec.action });
  for (const f of opt.findings || []) items.push({ title: f.title, level: f.evidence_level, impact: f.impact, action: f.action, risk: f.risk, scope: f.scope });
  if (!(opt.findings || []).length) {
    for (const r of (rec.recommendations || []).filter((r) => r.kind !== 'context')) items.push({ title: r.title, level: r.confidence, impact: evidence(r.evidence), action: r.action });
  }
  document.getElementById('look-meta').textContent = `last ${state.days} days \u00b7 rule-based \u00b7 nothing is changed for you`;
  if (!items.length) {
    return settle(sec, stateBox('Nothing stands out', opt.conclusion === 'abstain' || opt.status === 'ok'
      ? 'No rule found a pattern strong enough to act on in this window. That is not proof there is nothing to fix: short or sparse history cannot support a finding.'
      : 'No findings for this scope.'));
  }
  const list = el('ol', 'finds');
  items.slice(0, 3).forEach((it, i) => {
    const measured = ['measured', 'observed', 'experimentally_verified'].includes(it.level);
    const c = el('div', 'fc', el('h3', '', it.title), el('div', 'ev', tag(measured ? 'm' : 'e', titled(it.level || 'estimate'))), el('div', 'impact', it.impact || ''),
      el('p', 'do', el('b', '', 'DO'), it.action));
    if (it.risk) c.append(el('p', 'risk', 'Trade-off: ' + it.risk));
    const li = el('li', 'find', el('span', 'rank', String(i + 1)), c);
    list.append(li);
  });
  settle(sec, list);
}
function evidence(ev) {
  return Object.entries(ev || {}).filter(([, v]) => typeof v === 'number' || typeof v === 'string')
    .map(([k, v]) => `${titled(k)} ${typeof v === 'number' ? compact(v) : v}`).join(' \u00b7 ');
}

function renderHead(models, overview) {
  const t = models.totals, wk = overview && overview.week;
  const unk = (n) => (n ? `${exact(n)} call${n === 1 ? '' : 's'} did not report this` : 'every call reported it');
  const stat = (k, kind, value, note, extra) => {
    const s = el('div', 'stat', el('div', 'k', el('span', '', k), tag(kind)), el('div', 'v', value), el('div', 'n', note));
    if (extra) s.append(extra);
    return s;
  };
  const inOut = el('span', '', num(t.input_tokens.value), el('small', '', ' in / '), num(t.output_tokens.value), el('small', '', ' out'));
  const change = wk && wk.change_pct != null ? el('div', 'd', `${wk.change_pct > 0 ? '+' : ''}${Math.round(wk.change_pct)}% vs the previous ${state.days} days`) : null;
  SECTIONS.head.replaceChildren(
    stat('Calls', 'm', num(t.calls, { full: true }), `successful model calls, last ${state.days} days`),
    stat('Tokens', 'm', inOut, unk(Math.max(t.input_tokens.unknown_rows, t.output_tokens.unknown_rows))),
    stat('Cache-read share', 'm', num(t.cache_read_share, { pct: true }), 'of input tokens were served from the provider cache'),
    stat('Weighted units', 'e', num(t.weighted), 'proxy, not billing' + (t.weighted_unknown_rows ? `; ${exact(t.weighted_unknown_rows)} calls with unknown usage excluded` : ''), change),
  );
  SECTIONS.head.removeAttribute('aria-busy');
}

function renderUsage(models, overview) {
  const sec = SECTIONS.usage;
  document.getElementById('usage-meta').textContent = `last ${state.days} days`;
  const nodes = [];
  const by = overview && overview.week && overview.week.by_profile;
  if (by && by.length) {
    nodes.push(el('p', 'sub', 'By agent (share of weighted units)'));
    nodes.push(el('ul', 'agents', ...by.map(([name, pct]) => {
      const li = el('li', '', el('span', 'nm', label(name)), share(pct).firstChild, Object.assign(el('span', 'num'), { textContent: pct + '%' }));
      li.firstChild.title = label(name);
      return li;
    })));
  }
  if (!models.models.length) { nodes.push(stateBox('No calls in this window', 'Widen the day range, or import usage:', GET_DATA)); return settle(sec, ...nodes); }
  const head = el('tr', '', ...['Model', 'Calls', 'Input', 'Output', 'Cache read', 'Weighted', 'Share'].map((h, i) => {
    const th = el('th', i === 2 || i === 3 || i === 6 ? 'opt' : '', h); th.scope = 'col'; return th;
  }));
  const rows = models.models.map((m) => {
    const tr = el('tr', '', el('td', 't', m.model), el('td', '', num(m.calls, { full: true })), el('td', 'opt', num(m.input_tokens)), el('td', 'opt', num(m.output_tokens)),
      el('td', '', num(m.cache_read_share, { pct: true })), el('td', '', num(m.weighted)), el('td', 'opt', m.share_pct == null ? num(null) : share(m.share_pct)));
    tr.firstChild.title = m.model;
    return tr;
  });
  nodes.push(el('p', 'sub', 'By model'));
  const tbl = el('table', 'tbl', el('thead', '', head), el('tbody', '', ...rows));
  tbl.append(Object.assign(el('caption'), { className: 'sr', textContent: 'Usage by model' }));
  nodes.push(el('div', 'tablewrap', tbl));
  if (models.weighted_unknown_rows) nodes.push(el('p', 'hint', `${exact(models.weighted_unknown_rows)} calls have unknown usage: they count as calls but add nothing to token or weighted totals.`));
  settle(sec, ...nodes);
}

const niceMax = (v) => { const p = 10 ** Math.floor(Math.log10(v)); return [1, 2, 4, 5, 10].map((m) => m * p).find((m) => m >= v); };
// Daily trend: bars per UTC day. Days before the ledger starts are gaps (dashed), never zero-height bars.
function renderTrend(d) {
  const sec = SECTIONS.trend;
  const bs = d.buckets;
  const covered = bs.filter((b) => b.covered);
  if (!covered.length) return settle(sec, stateBox('No covered days', 'The ledger starts after this window.', GET_DATA));
  const wrap = el('div', 'chart');
  const draw = () => {
    const W = Math.max(280, wrap.clientWidth || 480), H = W > 500 ? 250 : 200, L = 40, T = 10, B = 26, plotW = W - L - 4, plotH = H - T - B;
    const max = niceMax(Math.max(1, ...bs.map((b) => b.weighted || 0)));
    const y = (v) => T + plotH - (v / max) * plotH;
    const slot = plotW / bs.length, bw = Math.max(2, Math.min(34, slot * 0.68));
    const s = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': `Weighted units per UTC day over the last ${d.days} days. Days before the ledger started are shown as gaps. Exact values are in the table below.` });
    for (const f of [0, 0.5, 1]) {
      s.append(svg('line', { x1: L, x2: W - 4, y1: y(max * f), y2: y(max * f), class: f ? 'grid-l' : 'base' }));
      s.append(svg('text', { x: L - 6, y: y(max * f) + 4, 'text-anchor': 'end' }, f ? compact(max * f) : '0'));
    }
    const every = Math.ceil(bs.length / Math.max(2, Math.floor(plotW / 54)));
    bs.forEach((b, i) => {
      const cx = L + slot * i + slot / 2;
      if (!b.covered) s.append(svg('line', { x1: cx - bw / 2, x2: cx + bw / 2, y1: y(0) - 1, y2: y(0) - 1, class: 'gap' }));
      else if (b.calls === 0) s.append(svg('rect', { x: cx - bw / 2, y: y(0) - 2, width: bw, height: 2, class: 'zero' }));
      else if (b.weighted == null) s.append(svg('rect', { x: cx - bw / 2, y: y(max * 0.18), width: bw, height: y(0) - y(max * 0.18), class: 'b part' }));
      else s.append(svg('rect', { x: cx - bw / 2, y: Math.min(y(b.weighted), y(0) - 1), width: bw, height: Math.max(1, y(0) - y(b.weighted)), rx: 1, class: 'b' }));
      if (i % every === 0 || i === bs.length - 1) s.append(svg('text', { x: cx, y: H - 8, 'text-anchor': 'middle' }, b.day.slice(5)));
    });
    wrap.replaceChildren(s);
  };
  settle(sec, wrap, el('div', 'key', el('span', '', 'weighted units'), el('span', 'k-part', 'usage unknown'), el('span', 'k-gap', 'before ledger starts (unknown, not 0)')));
  draw();
  const body = bodyOf(sec);
  const rows = bs.map((b) => el('tr', '', el('td', '', b.day), el('td', '', b.covered ? num(b.calls) : 'no ledger'), el('td', '', b.covered ? num(b.weighted) : num(null)), el('td', 'opt', b.covered ? num(b.cache_read_share, { pct: true }) : num(null))));
  const tbl = el('table', 'tbl', el('thead', '', el('tr', '', ...['UTC day', 'Calls', 'Weighted', 'Cache read'].map((h, i) => Object.assign(el('th', i === 3 ? 'opt' : ''), { textContent: h, scope: 'col' })))), el('tbody', '', ...rows));
  body.append(el('details', '', el('summary', '', 'Show exact values'), el('div', 'tablewrap', tbl)));
  observe('trend', wrap, draw);
  state.trend = d;
}

function renderSessions(d) {
  const sec = SECTIONS.sessions;
  document.getElementById('sessions-meta').textContent = `top ${d.sessions.length} of ${exact(d.total_sessions)} \u00b7 session = 8-char hash`;
  if (!d.sessions.length) return settle(sec, stateBox('No sessions in this window', 'Widen the day range, or import usage:', GET_DATA));
  const cols = [['Session', ''], ['Agent', 'l'], ['Model', 'l opt'], ['Calls', 'opt'], ['Peak prompt', ''], ['Rebuilds', ''], ['Weighted', ''], ['Last call (UTC)', 'opt']];
  const head = el('tr', '', ...cols.map(([h, c]) => Object.assign(el('th', c), { textContent: h, scope: 'col', title: h === 'Weighted' ? 'Weighted units (proxy, not billing)' : '' })));
  const rows = d.sessions.map((s) => {
    const agent = el('td', 't', label(s.profile) + (s.delegated ? ' \u00b7 delegated' : ''));
    agent.title = agent.textContent;
    const model = el('td', 't opt', s.model || 'unknown');
    return el('tr', '', el('td', 'mono', s.session), agent, model, el('td', 'opt', num(s.calls, { full: true })),
      el('td', '', num(s.peak_prompt_tokens)), el('td', '', num(s.cache_rebuilds)), el('td', '', num(s.weighted)), el('td', 'opt', el('span', 'num', (s.last_call || '').replace('T', ' ').slice(0, 16))));
  });
  const tbl = el('table', 'tbl', el('thead', '', head), el('tbody', '', ...rows));
  settle(sec, el('div', 'tablewrap', tbl), el('p', 'hint', 'Rebuilds are calls that wrote 30K or more cache tokens (measured). Peak prompt is the largest prompt the session sent.'));
}

function lineChart(bs) {
  const wrap = el('div', 'chart');
  const draw = () => {
    const W = Math.max(260, wrap.clientWidth || 420), H = 110, L = 34, T = 8, B = 22, plotW = W - L - 6, plotH = H - T - B;
    const slot = plotW / bs.length, x = (i) => L + slot * i + slot / 2, y = (v) => T + plotH - v * plotH;
    const s = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'Cache-read share per UTC day. Days without data are gaps; the line is not drawn across them.' });
    for (const f of [0, 0.5, 1]) {
      s.append(svg('line', { x1: L, x2: W - 6, y1: y(f), y2: y(f), class: f ? 'grid-l' : 'base' }));
      s.append(svg('text', { x: L - 6, y: y(f) + 4, 'text-anchor': 'end' }, Math.round(f * 100) + '%'));
    }
    let run = [];
    const flush = () => { if (run.length > 1) s.append(svg('polyline', { points: run.map(([i, v]) => `${x(i)},${y(v)}`).join(' '), class: 'ln' })); run = []; };
    bs.forEach((b, i) => {
      if (b.covered && b.cache_read_share != null) { run.push([i, b.cache_read_share]); } else flush();
    });
    flush();
    bs.forEach((b, i) => { if (b.covered && b.cache_read_share != null) s.append(svg('circle', { cx: x(i), cy: y(b.cache_read_share), r: 3, class: 'dot' })); });
    const every = Math.ceil(bs.length / Math.max(2, Math.floor(plotW / 54)));
    bs.forEach((b, i) => { if (i % every === 0 || i === bs.length - 1) s.append(svg('text', { x: x(i), y: H - 6, 'text-anchor': 'middle' }, b.day.slice(5))); });
    wrap.replaceChildren(s);
  };
  observe('cache-line', wrap, draw);
  queueMicrotask(draw);
  return wrap;
}

function renderContext(ctx, trend) {
  const sec = SECTIONS.context;
  const nodes = [];
  nodes.push(el('p', 'sub', 'Latest context size per Hermes chat (ticks: hand-off soon, now)'));
  const chats = (ctx && ctx.chats) || [];
  if (chats.length) {
    nodes.push(el('div', 'meters', ...chats.map((c) => {
      const mt = el('div', 'mt');
      mt.setAttribute('role', 'meter'); mt.setAttribute('aria-valuemin', '0'); mt.setAttribute('aria-valuemax', String(c.cap)); mt.setAttribute('aria-valuenow', String(c.context_tokens));
      mt.setAttribute('aria-label', `${label(c.profile)} context`);
      const fill = el('span', c.context_tokens >= ctx.handoff_soon ? 'hot' : '');
      fill.style.width = Math.min(100, (100 * c.context_tokens) / c.cap) + '%';
      mt.append(fill);
      for (const t of [ctx.handoff_soon, ctx.handoff_now]) { const i = el('i'); i.style.left = (100 * t) / c.cap + '%'; i.setAttribute('aria-hidden', 'true'); mt.append(i); }
      const age = c.age_s == null ? '' : c.age_s < 3600 ? Math.round(c.age_s / 60) + 'm ago' : Math.round(c.age_s / 3600) + 'h ago';
      return el('div', 'meter', el('span', 'nm', label(c.profile) + (c.main ? ' (main)' : '')), mt,
        el('span', 'num', `${compact(c.context_tokens)} / ${compact(c.cap)} \u00b7 ${titled(c.status)} \u00b7 ${age}`));
    })));
  } else {
    nodes.push(el('p', 'hint', 'No Hermes chat in this scope. The context meter reads Hermes sessions only; Claude Code and Codex ledgers have no live context size.'));
  }
  nodes.push(el('p', 'sub', 'Cache-read share per day (gaps = no data)'));
  nodes.push(trend && trend.buckets.some((b) => b.covered && b.cache_read_share != null) ? lineChart(trend.buckets) : el('p', 'hint', 'No day in this window reported cache fields.'));
  settle(sec, ...nodes);
}

const FMT = (name, v) => (v == null ? null : /share|rate/.test(name) ? Math.round(v * 100) + '%' : compact(v));
function renderAnoms(d) {
  const sec = SECTIONS.anoms;
  const s = d.summary || {};
  const flaggedDays = (d.days || []).flatMap((x) => Object.entries(x.metrics).filter(([, m]) => m.flagged).map(([k, m]) => [x.day, k, m]));
  const nodes = [];
  const line = `${s.days_flagged || 0} unusual day${s.days_flagged === 1 ? '' : 's'}, ${s.sessions_flagged || 0} unusual session${s.sessions_flagged === 1 ? '' : 's'}`;
  nodes.push(el('p', 'sub', line));
  const items = [];
  for (const [dy, k, m] of flaggedDays) {
    items.push(el('li', '', el('span', 'num', dy), el('span', '', `${titled(k)} ${FMT(k, m.value)} (${m.direction || 'off'}, baseline ${FMT(k, m.baseline_median) ?? 'n/a'})`), el('span', 'why', m.reason || '')));
  }
  for (const x of d.sessions || []) {
    for (const [k, m] of Object.entries(x.metrics)) {
      items.push(el('li', '', el('span', 'num', x.session), el('span', '', `${label(x.profile)} \u00b7 ${titled(k)} ${FMT(k, m.value)} (${m.direction || 'off'}, baseline ${FMT(k, m.baseline_median) ?? 'n/a'})`), el('span', 'why', m.reason || '')));
    }
  }
  if (items.length) nodes.push(el('ul', 'list', ...items.slice(0, 8)));
  else {
    const ns = s.metrics_not_scored || {};
    const why = Object.entries(ns).map(([k, v]) => `${v} metric-days: ${k}`).join('; ');
    nodes.push(el('p', 'hint', s.metrics_scored ? 'Nothing was unusual against the recent baseline.' : `Nothing could be scored yet${why ? ' (' + why + ')' : ''}. A baseline needs at least ${d.min_baseline} covered days; days before the ledger started are not scored.`));
  }
  if ((d.notes || []).length) nodes.push(el('p', 'hint', d.notes.slice(0, 3).join(' \u00b7 ')));
  settle(sec, ...nodes);
}

// ---- controls ----
function seg(host, items, current, pick) {
  host.replaceChildren(...items.map(([value, text, title]) => {
    const b = el('button', '', text);
    b.type = 'button';
    b.setAttribute('aria-pressed', String(String(value) === String(current)));
    if (title) b.title = title;
    b.addEventListener('click', () => pick(value));
    return b;
  }));
}
function drawControls() {
  const all = [['', 'All agents', 'Every ledger on this machine']];
  for (const s of state.sources) all.push([s.id, s.label, `${exact(s.calls)} calls recorded`]);
  seg(document.getElementById('sources'), all, state.source, (v) => { state.source = v; refreshAll(); });
  const dayItems = DAY_CHOICES.includes(state.days) ? DAY_CHOICES : [...DAY_CHOICES, state.days].sort((a, b) => a - b);
  seg(document.getElementById('days'), dayItems.map((n) => [n, n === 1 ? '24h' : n + 'd']), state.days, (v) => { state.days = +v; refreshAll(); });
}
function syncUrl() {
  const p = new URLSearchParams({ days: state.days });
  if (state.source) p.set('source', state.source);
  history.replaceState(null, '', '?' + p);
}

function onboarding(reason) {
  const o = document.getElementById('onboarding');
  o.hidden = false;
  o.className = 'onboard';
  o.replaceChildren(el('h1', '', reason), el('p', 'hint', 'TokenScope reads local ledgers only. Import the usage your agents already recorded, then reload this page:'),
    el('ul', '', el('li', '', el('code', 'cmd', 'tokenscope ingest claude-code'), el('p', 'hint', ' reads Claude Code transcripts (read-only).')),
      el('li', '', el('code', 'cmd', 'tokenscope ingest codex'), el('p', 'hint', ' reads Codex session files (read-only).')),
      el('li', '', el('code', 'cmd', 'tokenscope demo --out ./demo'), el('p', 'hint', ' writes synthetic data, then run tokenscope dashboard --home ./demo.'))),
    el('p', 'hint', 'Hermes Agent records live once the TokenScope plugin is enabled.'));
  document.querySelector('.controls').hidden = true;
  for (const s of document.querySelectorAll('main > section, main > .grid')) s.hidden = true;
}

function refreshAll(hard = false) {
  if (state.ctl) state.ctl.abort();
  const ctl = state.ctl = new AbortController();
  oldest = 0;
  document.getElementById('age').textContent = '';
  syncUrl();
  drawControls();
  for (const k of Object.keys(SECTIONS)) busy(SECTIONS[k]);
  const memo = new Map();  // one request per route+range per refresh, however many sections use it
  const get = (route, extra = {}) => {
    const key = route + JSON.stringify(extra);
    if (!memo.has(key)) {
      memo.set(key, api(route, hard ? { ...extra, refresh: '1' } : extra, ctl.signal)
        .catch((e) => (e.name === 'AbortError' ? null : { status: 'error', issues: ['could not reach the local server'] })));
    }
    return memo.get(key);
  };
  const d = { days: state.days }, t = { days: Math.max(state.days, 7) }, a = { days: Math.max(state.days, 14) };
  section('head', [['models', d], ['overview', d]], renderHead, 'Headline numbers', get, ctl);
  section('usage', [['models', d], ['overview', d]], renderUsage, 'Usage', get, ctl);
  section('trend', [['trend', t]], renderTrend, 'Trend', get, ctl);
  section('sessions', [['sessions', d]], renderSessions, 'Sessions', get, ctl);
  section('context', [['context'], ['trend', t]], renderContext, 'Context', get, ctl);
  section('anoms', [['anomalies', a]], renderAnoms, 'Anomalies', get, ctl);
  section('look', [['optimise', d], ['recommendations', d]], (o, r) => renderLook(o, r || {}), 'Findings', get, ctl);
}

// Fetch the ledger list (hard: bypass the server cache, so a ledger created while the page is open shows up).
async function loadSources(hard) {
  const res = await api('sources', hard ? { refresh: '1' } : {}, state.ctl.signal).catch(() => null);
  if (res && res.status === 'ok') {
    state.sources = res.sources;
    labels.clear();
    for (const s of res.sources) labels.set(s.id, s.label);
    if (state.source && !labels.has(state.source)) state.source = '';
  }
  return res;
}

async function start() {
  if (!TOKEN) return onboarding('This page needs the URL that tokenscope dashboard printed');
  for (const k of Object.keys(SECTIONS)) skeleton(SECTIONS[k], k === 'head' ? 0 : 4);
  state.ctl = new AbortController();
  document.getElementById('refresh').addEventListener('click', async () => { await loadSources(true); refreshAll(true); });
  seg(document.getElementById('days'), DAY_CHOICES.map((n) => [n, n === 1 ? '24h' : n + 'd']), state.days, () => {});
  const res = await loadSources(false);
  if (!res || res.status !== 'ok') return onboarding(res ? (res.issues || ['the server refused the request']).join('; ') : 'The local server did not answer');
  if (!res.sources.length) { drawControls(); return onboarding('No ledgers found yet'); }
  refreshAll();
}
start();
