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
  ctx: document.getElementById('sec-ctx'), look: document.getElementById('sec-look'), head: document.getElementById('sec-head'),
  usage: document.getElementById('sec-usage'), trend: document.getElementById('sec-trend'), sessions: document.getElementById('sec-sessions'),
  context: document.getElementById('sec-context'), anoms: document.getElementById('sec-anoms'),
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

// A native <details> disclosure: keyboard-operable (Enter/Space on the summary) and announced as expanded/collapsed.
function disclose(summaryText, ...kids) {
  return el('details', 'more', el('summary', '', summaryText), el('div', 'more-body', ...kids));
}
const ago = (s) => (s == null ? null : s < 90 ? 'just now' : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`);
const hhmm = (iso) => (iso ? iso.replace('T', ' ').slice(0, 16) + ' UTC' : 'unknown time');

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
function noteAge(s) { oldest = Math.max(oldest, s); document.getElementById('age').textContent = `data cached ${oldest}s ago`; }

// ---- attention: context status ----
function meters(ctx, chats = ctx.chats) {
  return el('div', 'meters', ...chats.map((c) => {
    const mt = el('div', 'mt');
    mt.setAttribute('role', 'meter'); mt.setAttribute('aria-valuemin', '0'); mt.setAttribute('aria-valuemax', String(c.cap)); mt.setAttribute('aria-valuenow', String(c.context_tokens));
    mt.setAttribute('aria-label', `${label(c.profile)} context`);
    mt.setAttribute('aria-valuetext', `${exact(c.context_tokens)} of ${exact(c.cap)} tokens, ${c.status}, measured ${ago(c.age_s) || 'at an unknown time'}`);
    const fill = el('span', c.status === 'idle' ? 'old' : c.context_tokens >= ctx.handoff_soon ? 'hot' : '');
    fill.style.width = Math.min(100, (100 * c.context_tokens) / c.cap) + '%';
    mt.append(fill);
    for (const t of [ctx.handoff_soon, ctx.handoff_now]) { const i = el('i'); i.style.left = (100 * t) / c.cap + '%'; i.setAttribute('aria-hidden', 'true'); mt.append(i); }
    const when = c.age_s == null ? 'time unknown' : ago(c.age_s);
    return el('div', 'meter' + (c.status === 'idle' ? ' idle' : ''), el('span', 'nm', label(c.profile) + (c.main ? ' (main)' : '')), mt,
      el('span', 'num', `${compact(c.context_tokens)} / ${compact(c.cap)} \u00b7 ${c.status === 'idle' ? 'idle, old reading' : c.status} \u00b7 ${when}`));
  }));
}
function renderCtx(ctx) {
  const sec = SECTIONS.ctx;
  const chats = ctx.chats || [];
  const nodes = [];
  if (!chats.length) {
    nodes.push(el('p', 'lead quiet', 'No context reading for this scope'),
      el('p', 'hint', 'Context size is read from Hermes chats only. Claude Code and Codex ledgers do not record a live context size.'));
    return settle(sec, ...nodes);
  }
  const a = ctx.attention;
  const live = chats.filter((c) => c.status !== 'idle');
  let lead, cls, note;
  if (a) {
    cls = a.status === 'handoff now' ? 'lead warn now' : 'lead warn';
    lead = `${a.status === 'handoff now' ? 'Hand off now' : 'Hand-off soon'}: ${label(a.profile)} chat`;
    note = el('span', '', `${compact(a.context_tokens)} of ${compact(a.cap)} tokens (${a.pct}%). Measured ${ago(a.age_s)}, `, el('span', 'nw', hhmm(a.measured_at)), '.');
  } else if (live.length) {
    const top = live.reduce((m, c) => (c.context_tokens > m.context_tokens ? c : m));
    cls = 'lead ok'; lead = 'No chat is near a hand-off';
    note = el('span', '', `Largest active chat: ${label(top.profile)}, ${compact(top.context_tokens)} of ${compact(top.cap)} tokens (${top.pct}%). Measured ${ago(top.age_s)}, `, el('span', 'nw', hhmm(top.measured_at)), '.');
  } else {
    const last = chats.reduce((m, c) => (c.started_at > m.started_at ? c : m));
    cls = 'lead quiet'; lead = 'No live reading';
    note = `Every chat has been idle for over ${Math.round(ctx.stale_s / 3600)} h, so its size is not current. Last measured ${ago(last.age_s)} (${label(last.profile)}, ${hhmm(last.measured_at)}).`;
  }
  nodes.push(el('p', cls, lead), el('p', 'note', note));
  const focus = a || (live.length ? live.reduce((m, c) => (c.context_tokens > m.context_tokens ? c : m)) : null);
  if (focus) nodes.push(meters(ctx, [focus]));
  if (a) nodes.push(el('p', 'do', el('b', '', 'Suggestion'), 'Start a fresh chat with a short hand-off note before the context fills up.'));
  nodes.push(disclose(`Per-agent context and thresholds (${chats.length})`, meters(ctx),
    el('p', 'hint', `Hand-off soon at ${compact(ctx.handoff_soon)} tokens, hand off now at ${compact(ctx.handoff_now)}, of a ${compact(ctx.cap)} context (the ticks on each bar). ` +
      `A chat whose last call is over ${Math.round(ctx.stale_s / 3600)} h old is idle: its reading is shown but never raised as a warning. Measured from the ledger, not live from the agent.`)));
  settle(sec, ...nodes);
}

// ---- attention: findings ----
function renderLook(opt, rec) {
  const sec = SECTIONS.look;
  const items = (opt.findings || []).map((f) => ({ ...f, p: f.plain || { headline: f.title, observation: f.impact, evidence: titled(f.evidence_level), measured: f.evidence_level === 'observed' } }));
  if (!items.length) {
    for (const r of (rec.recommendations || []).filter((r) => r.kind !== 'context')) {
      items.push({ p: { headline: r.title, observation: evidence(r.evidence), evidence: titled(r.confidence || 'estimate'), measured: r.confidence === 'measured' }, action: r.action });
    }
  }
  const shown = items.slice(0, 3);
  document.getElementById('look-meta').textContent = items.length ? `${shown.length} of ${items.length} \u00b7 last ${state.days} days` : `last ${state.days} days`;
  if (!items.length) {
    return settle(sec, stateBox('Nothing stands out', opt.conclusion === 'abstain' || opt.status === 'ok'
      ? 'No rule found a pattern strong enough to act on in this window. That is not proof there is nothing to improve: short or sparse history cannot support a finding.'
      : 'No findings for this scope.'));
  }
  const list = el('ol', 'finds');
  shown.forEach((it) => {
    const c = el('li', 'find', el('h4', '', it.p.headline));
    if (it.p.observation) c.append(el('p', 'obs', it.p.observation));
    c.append(el('div', 'ev', tag(it.p.measured ? 'm' : 'e', it.p.evidence)));
    c.append(el('p', 'do', el('b', '', 'Suggestion'), it.action));
    const why = [];
    if (it.title && it.title !== it.p.headline) why.push(row('Rule', `${it.rule ? it.rule + ': ' : ''}${it.title}`));
    if (it.impact && it.plain) why.push(row('Evidence', it.impact));
    if (it.reason) why.push(row('Why it was raised', it.reason));
    if (it.cause) why.push(row('Possible cause', it.cause));
    if ((it.alternatives || []).length) why.push(row('Other explanations', it.alternatives.join(' \u00b7 ')));
    if ((it.tradeoffs || []).length) why.push(row('Trade-offs', it.tradeoffs.join(' \u00b7 ')));
    else if (it.risk) why.push(row('Trade-off', it.risk));
    if (it.verify) why.push(row('How to check it worked', it.verify));
    if ((it.limitations || []).length) why.push(row('Limits of this finding', it.limitations.join(' \u00b7 ')));
    if (it.inspect) why.push(row('Look closer', el('code', 'cmd', it.inspect)));
    if (why.length) c.append(disclose('Why am I seeing this?', el('dl', 'why', ...why)));
    list.append(c);
  });
  const nodes = [list, el('p', 'hint order', opt.order || 'Ordered by strength of evidence. Sizes are not compared between cards.')];
  if (items.length > 3) {
    const rest = el('ul', 'list', ...items.slice(3).map((it) => el('li', '', el('span', 'num', '\u2022'), el('span', '', `${it.p.headline}${it.p.observation ? ' \u2014 ' + it.p.observation : ''}`))));
    nodes.push(disclose(`View ${items.length - 3} more finding${items.length - 3 === 1 ? '' : 's'}`, rest));
  }
  settle(sec, ...nodes);
}
function row(k, v) { return el('div', 'wr', el('dt', '', k), el('dd', '', v)); }
function evidence(ev) {
  return Object.entries(ev || {}).filter(([, v]) => typeof v === 'number' || typeof v === 'string')
    .map(([k, v]) => `${titled(k)} ${typeof v === 'number' ? compact(v) : v}`).join(' \u00b7 ');
}

// ---- overview ----
function weightsText(models) {
  const w = models.weights;
  if (!w) return 'Weighted units add up input, output, cache-read and cache-write tokens with fixed weights.';
  const part = (k, n) => `${n} \u00d7 ${titled(k).replace(/ tokens$/, '')}`;
  return `Weighted units = ${Object.entries(w).map(([k, v]) => part(k, v)).join(' + ')} tokens${models.model_multipliers ? ', times any model multipliers you configured' : ''}. ` +
    'They let you compare usage across days, agents and models. They are not a price, a bill or a saving.';
}
function renderHead(models, overview) {
  const t = models.totals, wk = overview && overview.week;
  const unk = (n) => (!t.calls ? 'no calls in this window' : n ? `${exact(n)} call${n === 1 ? '' : 's'} did not report this` : 'every call reported it');
  const stat = (k, kind, value, note, ...extra) => el('div', 'stat', el('div', 'k', el('span', '', k), tag(kind)), el('div', 'v', value), el('div', 'n', note), ...extra);
  const inOut = el('span', '', num(t.input_tokens.value), el('small', '', ' in / '), num(t.output_tokens.value), el('small', '', ' out'));
  const change = wk && wk.change_pct != null ? el('div', 'd', `${wk.change_pct > 0 ? '+' : ''}${Math.round(wk.change_pct)}% vs the previous ${state.days} days`) : null;
  SECTIONS.head.replaceChildren(
    stat('Calls', 'm', num(t.calls, { full: true }), `successful model calls, last ${state.days} days`),
    stat('Input / output tokens', 'm', inOut, unk(Math.max(t.input_tokens.unknown_rows, t.output_tokens.unknown_rows))),
    stat('Cache-read share', 'm', num(t.cache_read_share, { pct: true }), 'of input tokens were served from the provider cache'),
    stat('Relative usage', 'e', el('span', '', num(t.weighted), el('small', '', ' weighted units')),
      'an estimate for comparing usage, not a bill' + (t.weighted_unknown_rows ? `; ${exact(t.weighted_unknown_rows)} calls with unknown usage excluded` : ''),
      change, disclose('How is this calculated?', el('p', 'hint', weightsText(models)))),
  );
  SECTIONS.head.removeAttribute('aria-busy');
  // "where is it coming from", answered above the fold; the full split is in the usage section below
  const by = (wk && wk.by_profile) || [], m0 = models.models[0];
  const parts = [];
  if (!state.source && by.length) parts.push(`Leading agent: ${label(by[0][0])} (${Math.round(by[0][1])}%)`);
  if (m0) parts.push(`leading model: ${m0.model}${m0.share_pct == null ? '' : ` (${Math.round(m0.share_pct)}%)`}`);
  const line = document.getElementById('lead-line');
  line.textContent = parts.length ? parts.join(' \u00b7 ').replace(/^l/, 'L') + ' of relative usage.' : '';
}

function bars(items) {
  return el('ul', 'agents', ...items.map(([name, pct, title]) => {
    const li = el('li', '', el('span', 'nm', name), share(pct ?? 0).firstChild, pct == null ? num(null) : Object.assign(el('span', 'num'), { textContent: Math.round(pct) + '%' }));
    li.firstChild.title = title || name;
    return li;
  }));
}
function modelTable(models) {
  const head = el('tr', '', ...['Model', 'Calls', 'Input', 'Output', 'Cache read', 'Weighted units', 'Share'].map((h) => Object.assign(el('th', ''), { textContent: h, scope: 'col' })));
  const rows = models.models.map((m) => {
    const tr = el('tr', '', el('td', 't', m.model), el('td', '', num(m.calls, { full: true })), el('td', '', num(m.input_tokens)), el('td', '', num(m.output_tokens)),
      el('td', '', num(m.cache_read_share, { pct: true })), el('td', '', num(m.weighted)), el('td', '', m.share_pct == null ? num(null) : share(m.share_pct)));
    tr.firstChild.title = m.model;
    return tr;
  });
  const tbl = el('table', 'tbl', el('caption', 'sr', 'Usage by model'), el('thead', '', head), el('tbody', '', ...rows));
  return el('div', 'tablewrap', tbl);
}
const TOP = 5;
function renderUsage(models, overview) {
  const sec = SECTIONS.usage;
  document.getElementById('usage-meta').textContent = `share of weighted units \u00b7 last ${state.days} days`;
  const nodes = [];
  const by = (overview && overview.week && overview.week.by_profile) || [];
  if (by.length > 1 || (by.length === 1 && !state.source)) {
    nodes.push(el('p', 'sub', 'Agents'));
    nodes.push(bars(by.slice(0, TOP).map(([name, pct]) => [label(name), pct])));
    if (by.length > TOP) nodes.push(el('p', 'hint', `${by.length - TOP} more agent${by.length - TOP === 1 ? '' : 's'} share the remaining ${Math.max(0, 100 - by.slice(0, TOP).reduce((s, [, p]) => s + p, 0)).toFixed(0)}%.`));
  }
  if (!models.models.length) { nodes.push(stateBox('No calls in this window', 'Widen the date range, or import usage:', GET_DATA)); return settle(sec, ...nodes); }
  nodes.push(el('p', 'sub', 'Models'));
  nodes.push(bars(models.models.slice(0, 3).map((m) => [m.model, m.share_pct])));
  if (models.models.length > 3) {
    const rest = models.models.slice(3), pct = rest.reduce((t, m) => t + (m.share_pct || 0), 0);
    nodes.push(el('p', 'hint', `${rest.length} more model${rest.length === 1 ? '' : 's'} share the remaining ${Math.round(pct)}%.`));
  }
  nodes.push(disclose(`View all models (${models.models.length})`, modelTable(models),
    models.weighted_unknown_rows ? el('p', 'hint', `${exact(models.weighted_unknown_rows)} calls have unknown usage: they count as calls but add nothing to token or weighted totals.`) : null));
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
    const s = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': `Relative usage (weighted units) per UTC day over the last ${d.days} days. Days before the ledger started are shown as gaps. Exact values are in the table below.` });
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
  settle(sec, wrap, el('div', 'key', el('span', '', 'weighted units (relative usage)'), el('span', 'k-part', 'usage unknown'), el('span', 'k-gap', 'before ledger starts (unknown, not 0)')));
  draw();
  const body = bodyOf(sec);
  const rows = bs.map((b) => el('tr', '', el('td', '', b.day), el('td', '', b.covered ? num(b.calls) : 'no ledger'), el('td', '', b.covered ? num(b.weighted) : num(null)), el('td', '', b.covered ? num(b.cache_read_share, { pct: true }) : num(null))));
  const tbl = el('table', 'tbl', el('thead', '', el('tr', '', ...['UTC day', 'Calls', 'Weighted units', 'Cache read'].map((h, i) => Object.assign(el('th', ''), { textContent: h, scope: 'col' })))), el('tbody', '', ...rows));
  body.append(el('details', '', el('summary', '', 'Show exact values'), el('div', 'tablewrap', tbl)));
  observe('trend', wrap, draw);
  state.trend = d;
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

function sessionTable(d) {
  const cols = ['Session', 'Agent', 'Model', 'Calls', 'Peak prompt', 'Rebuilds', 'Weighted units', 'Last call (UTC)'];
  const head = el('tr', '', ...cols.map((h, i) => Object.assign(el('th', i < 3 ? 'l' : ''), { textContent: h, scope: 'col' })));
  const rows = d.sessions.map((s) => {
    const agent = el('td', 't', label(s.profile) + (s.delegated ? ' \u00b7 delegated' : ''));
    agent.title = agent.textContent;
    const model = el('td', 't', s.model || 'unknown');
    model.title = model.textContent;
    return el('tr', '', el('td', 'mono', s.session), agent, model, el('td', '', num(s.calls, { full: true })),
      el('td', '', num(s.peak_prompt_tokens)), el('td', '', num(s.cache_rebuilds)), el('td', '', num(s.weighted)), el('td', '', el('span', 'num', (s.last_call || '').replace('T', ' ').slice(0, 16))));
  });
  return el('div', 'tablewrap', el('table', 'tbl', el('caption', 'sr', 'Heaviest sessions, all fields'), el('thead', '', head), el('tbody', '', ...rows)));
}
function renderSessions(d) {
  const sec = SECTIONS.sessions;
  document.getElementById('sessions-meta').textContent = `${exact(d.total_sessions)} session${d.total_sessions === 1 ? '' : 's'} \u00b7 last ${state.days} days`;
  if (!d.sessions.length) return settle(sec, stateBox('No sessions in this window', 'Widen the date range, or import usage:', GET_DATA));
  const top = el('ol', 'tops', ...d.sessions.slice(0, 3).map((s) => el('li', '',
    el('span', 'mono', s.session), el('span', 'nm', label(s.profile) + (s.delegated ? ' \u00b7 delegated' : '')),
    el('span', 'num', compact(s.weighted) == null ? 'usage not reported' : `${compact(s.weighted)} weighted units`),
    el('span', 'num dim', s.peak_prompt_tokens == null ? '' : `peak prompt ${compact(s.peak_prompt_tokens)}`))));
  settle(sec, top, disclose(`View session details (top ${d.sessions.length})`, sessionTable(d),
    el('p', 'hint', 'Session = 8-character hash, never the raw id. Rebuilds are calls that wrote 30K or more cache tokens (measured). Peak prompt is the largest prompt the session sent.')));
}

function renderContext(trend) {
  settle(SECTIONS.context, el('p', 'sub', 'Cache-read share per UTC day (gaps = no data)'),
    trend.buckets.some((b) => b.covered && b.cache_read_share != null) ? lineChart(trend.buckets) : el('p', 'hint', 'No day in this window reported cache fields.'),
    el('p', 'hint', 'A higher share means more of each prompt was served from the provider cache. Exact values are in the usage chart\u2019s table.'));
}

// The primary line never says "0 unusual" unless something was actually scored (assessment === 'assessed').
function anomalyLine(d) {
  const s = d.summary || {};
  const as = d.assessment || { days: s.metrics_scored ? 'assessed' : 'insufficient_history',
    sessions: !s.sessions_considered ? 'nothing_to_assess' : s.sessions_considered - (s.sessions_unscored || 0) > 0 ? 'assessed' : 'insufficient_history' };
  const n = (k, word) => `${k || 0} unusual ${word}${k === 1 ? '' : 's'}`;
  if (as.days !== 'assessed' && as.sessions !== 'assessed') return ['Not enough history yet to assess unusual activity', false, null];
  const done = [], notYet = [];
  if (as.days === 'assessed') done.push(n(s.days_flagged, 'day')); else notYet.push('days');
  if (as.sessions === 'assessed') done.push(n(s.sessions_flagged, 'session'));
  else if (as.sessions === 'insufficient_history') notYet.push('sessions');
  const sub = [notYet.length ? `Not enough history yet to assess ${notYet.join(' or ')}.` : null,
    as.sessions === 'nothing_to_assess' ? 'No sessions in this window to assess.' : null].filter(Boolean).join(' ');
  return [done.join(' \u00b7 '), true, sub || null];
}
const FMT = (name, v) => (v == null ? null : /share|rate/.test(name) ? Math.round(v * 100) + '%' : compact(v));
function renderAnoms(d) {
  const sec = SECTIONS.anoms;
  const s = d.summary || {};
  const [lead, assessed, sub] = anomalyLine(d);
  const nodes = [el('p', assessed ? 'lead' : 'lead quiet', lead)];
  if (sub) nodes.push(el('p', 'note', sub));
  const items = [];
  for (const x of d.days || []) {
    for (const [k, m] of Object.entries(x.metrics)) if (m.flagged) items.push(el('li', '', el('span', 'num', x.day), el('span', '', `${titled(k)} ${FMT(k, m.value)} (${m.direction || 'off'}, baseline ${FMT(k, m.baseline_median) ?? 'n/a'})`), el('span', 'why', m.reason || '')));
  }
  for (const x of d.sessions || []) {
    for (const [k, m] of Object.entries(x.metrics)) items.push(el('li', '', el('span', 'num', x.session), el('span', '', `${label(x.profile)} \u00b7 ${titled(k)} ${FMT(k, m.value)} (${m.direction || 'off'}, baseline ${FMT(k, m.baseline_median) ?? 'n/a'})`), el('span', 'why', m.reason || '')));
  }
  if (items.length) nodes.push(el('ul', 'list', ...items.slice(0, 5)));
  else if (assessed) nodes.push(el('p', 'hint', 'Nothing scored was unusual against your recent baseline.'));
  const ns = Object.entries(s.metrics_not_scored || {}).map(([k, v]) => `${v} metric-days: ${k}`).join('; ');
  const detail = [el('p', 'hint', `A day is scored only when it has a baseline of at least ${d.min_baseline} covered days; days before the ledger started are not scored. ` +
    `Scored: ${exact(s.metrics_scored || 0)} metric-days, ${exact((s.sessions_considered || 0) - (s.sessions_unscored || 0))} of ${exact(s.sessions_considered || 0)} sessions.`)];
  if (ns) detail.push(el('p', 'hint', `Not scored: ${ns}.`));
  if (items.length > 5) detail.push(el('ul', 'list', ...items.slice(5)));
  if ((d.notes || []).length) detail.push(el('p', 'hint', d.notes.slice(0, 3).join(' \u00b7 ')));
  nodes.push(disclose(items.length > 5 ? `Coverage, baseline and ${items.length - 5} more` : 'Coverage and baseline', ...detail));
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

// Agent picker: one choice (the server takes a single source). Active = a call inside the selected date range.
const picker = { open: false, all: false, nav: false };
const isActive = (s) => !!s.last_call && Date.now() - Date.parse(s.last_call) <= state.days * 86400e3;
function pickerItems() {
  const qv = document.getElementById('agent-q').value.trim().toLowerCase();
  const sorted = [...state.sources].sort((a, b) => (isActive(b) - isActive(a)) || String(b.last_call || '').localeCompare(String(a.last_call || '')) || a.label.localeCompare(b.label));
  const active = sorted.filter(isActive);
  const pool = qv || picker.all ? sorted : sorted.filter((s) => isActive(s) || s.id === state.source);
  return { list: pool.filter((s) => !qv || s.label.toLowerCase().includes(qv) || s.id.toLowerCase().includes(qv)), active: active.length, total: sorted.length, qv };
}
function drawPicker() {
  const cur = document.getElementById('agent-current');
  cur.textContent = state.source ? label(state.source) : 'All agents';
  const { list, active, total, qv } = pickerItems();
  const ul = document.getElementById('agent-list');
  const opt = (id, text, note, inactive) => {
    const inp = Object.assign(document.createElement('input'), { type: 'radio', name: 'agent', value: id, checked: id === state.source });
    // Arrow keys only move the choice (native radio behaviour); any other activation (pointer, assistive technology,
    // Enter, Space, Done) applies it. An arrow key fires a click synchronously after its keydown, so the flag set
    // there and cleared on the next task tells the two apart without relying on click.detail.
    inp.addEventListener('click', () => { if (!picker.nav) applyPick(id); });
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); applyPick(id); } });
    return el('li', inactive ? 'inactive' : '', el('label', '', inp, el('span', 'ol', text), el('span', 'on', note)));
  };
  const items = [];
  if (!qv) items.push(opt('', 'All agents', `${total} ledger${total === 1 ? '' : 's'}`, false));
  for (const s of list) items.push(opt(s.id, s.label, isActive(s) ? `${compact(s.calls)} call${s.calls === 1 ? '' : 's'}` : s.calls ? 'no calls in range' : 'no calls recorded', !isActive(s)));
  ul.replaceChildren(...items);
  document.getElementById('agent-count').textContent = qv ? `${list.length} match${list.length === 1 ? '' : 'es'}`
    : `${active} active in the last ${state.days === 1 ? '24 h' : state.days + ' days'}${picker.all ? `, ${total - active} inactive shown` : ''}`;
  const more = document.getElementById('agent-more');
  more.hidden = !!qv || active === total;
  more.textContent = picker.all ? 'Hide inactive agents' : `Show all (${total - active} inactive)`;
  more.setAttribute('aria-pressed', String(picker.all));
}
function applyPick(id) {
  const changed = id !== state.source;
  state.source = id;
  closePicker(true);
  if (changed) refreshAll();
}
function openPicker() {
  picker.open = true;
  document.getElementById('agent-panel').hidden = false;
  document.getElementById('agent-btn').setAttribute('aria-expanded', 'true');
  drawPicker();
  // touch screens: focus the current choice, not the search box, so the on-screen keyboard does not cover the list
  const coarse = window.matchMedia && matchMedia('(pointer: coarse)').matches;
  (coarse && document.querySelector('#agent-list input:checked')) ? document.querySelector('#agent-list input:checked').focus() : document.getElementById('agent-q').focus();
}
function closePicker(focus) {
  picker.open = false;
  document.getElementById('agent-panel').hidden = true;
  document.getElementById('agent-btn').setAttribute('aria-expanded', 'false');
  document.getElementById('agent-q').value = '';
  if (focus) document.getElementById('agent-btn').focus();
}
function wirePicker() {
  document.getElementById('agent-btn').addEventListener('click', () => (picker.open ? closePicker(false) : openPicker()));
  document.getElementById('agent-q').addEventListener('input', drawPicker);
  document.getElementById('agent-list').addEventListener('keydown', (e) => {
    if (e.key.startsWith('Arrow')) { picker.nav = true; setTimeout(() => { picker.nav = false; }); }
  });
  document.getElementById('agent-more').addEventListener('click', () => { picker.all = !picker.all; drawPicker(); });
  document.getElementById('agent-done').addEventListener('click', () => {
    const c = document.querySelector('#agent-list input:checked');
    c ? applyPick(c.value) : closePicker(true);
  });
  document.getElementById('agent-q').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); const f = document.querySelector('#agent-list input:checked') || document.querySelector('#agent-list input'); if (f) f.focus(); }
  });
  document.getElementById('picker').addEventListener('keydown', (e) => { if (e.key === 'Escape' && picker.open) { e.preventDefault(); closePicker(true); } });
  document.addEventListener('click', (e) => { if (picker.open && !document.getElementById('picker').contains(e.target)) closePicker(false); });
}

function drawControls() {
  drawPicker();
  const dayItems = DAY_CHOICES.includes(state.days) ? DAY_CHOICES : [...DAY_CHOICES, state.days].sort((a, b) => a - b);
  seg(document.getElementById('days'), dayItems.map((n) => [n, n === 1 ? '24h' : n + 'd', n === 1 ? 'Last 24 hours' : `Last ${n} days`]), state.days, (v) => { state.days = +v; refreshAll(); });
  document.getElementById('scope-line').textContent = `Showing ${state.source ? label(state.source) : 'all agents'} \u00b7 ${state.days === 1 ? 'last 24 hours' : `last ${state.days} days`}`;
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
  for (const s of document.querySelectorAll('main > section, main > .scope')) s.hidden = true;
}

function refreshAll(hard = false) {
  if (state.ctl) state.ctl.abort();
  const ctl = state.ctl = new AbortController();
  oldest = 0;
  document.getElementById('age').textContent = '';
  document.getElementById('lead-line').textContent = '';  // never leave the previous scope's leader visible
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
  section('ctx', [['context']], renderCtx, 'Context status', get, ctl);
  section('look', [['optimise', d], ['recommendations', d]], (o, r) => renderLook(o, r || {}), 'Findings', get, ctl);
  section('head', [['models', d], ['overview', d]], renderHead, 'Overview', get, ctl);
  section('trend', [['trend', t]], renderTrend, 'Trend', get, ctl);
  section('usage', [['models', d], ['overview', d]], renderUsage, 'Usage', get, ctl);
  section('sessions', [['sessions', d]], renderSessions, 'Sessions', get, ctl);
  section('anoms', [['anomalies', a]], renderAnoms, 'Unusual activity', get, ctl);
  section('context', [['trend', t]], renderContext, 'Cache', get, ctl);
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
  for (const k of Object.keys(SECTIONS)) skeleton(SECTIONS[k], k === 'head' ? 0 : 3);
  state.ctl = new AbortController();
  wirePicker();
  document.getElementById('refresh').addEventListener('click', async () => { await loadSources(true); refreshAll(true); });
  seg(document.getElementById('days'), DAY_CHOICES.map((n) => [n, n === 1 ? '24h' : n + 'd']), state.days, () => {});
  const res = await loadSources(false);
  if (!res || res.status !== 'ok') return onboarding(res ? (res.issues || ['the server refused the request']).join('; ') : 'The local server did not answer');
  if (!res.sources.length) { drawControls(); return onboarding('No ledgers found yet'); }
  refreshAll();
}
start();
